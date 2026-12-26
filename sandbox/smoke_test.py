"""Smoke tests for the Starr Health Claims Copilot sandbox.

Covers:
1. SOAPClient session expiry recovery & single-flight concurrent refresh against mock_soap_server.py.
2. SOAPClient TTL cache hit & disk cache persistence.
3. SOAPClient retry/backoff on transient HTTP 503 and circuit breaker opening.
4. Claims index & gold set loader sanity check.
5. Page deduplication (exact bytes, normalized text, and near-duplicate Jaccard similarity).
6. Document classification, line-item categorization, and structured entity extraction.
7. Async IngestionQueue processing multi-file claims concurrently.
8. Deterministic policy rule math (non-payables, proportionate deduction,
   cataract sub-limit, co-pay, and waiting periods).
"""

from __future__ import annotations

import secrets
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

TEST_SOAP_USER = "test-user"
TEST_SOAP_PASS = secrets.token_hex(8)

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mock_soap_server import start_mock_server
from src.adapters.claims_loader import (
    get_unique_policy_numbers,
    load_claims_index,
    load_gold_set,
    summarize_local_claims,
)
from src.adapters.soap import MemberProfile, SOAPCircuitOpenError, SOAPClient
from src.config import SOAPConfig
from src.ingestion import (
    BillLineItem,
    ExtractedClaimData,
    IngestionQueue,
    PageDocument,
    categorize_line_item,
    classify_document_type,
    deduplicate_pages,
    extract_claim_entities,
    normalize_hindi_terms,
)
from src.api import WorkbenchApp, start_workbench_server
from src.fraud import CrossClaimIndex, detect_fraud_and_inconsistencies
from src.pipeline import ClaimsCopilotPipeline
from src.reasoning import ImmutableAuditLog, synthesize_adjudication
from src.rules import evaluate_claim_rules
from src.storage import PostgresStore


# ---------------------------------------------------------------------------
# 1. SOAPClient Session Expiry Recovery + Cache + Single-Flight Test
# ---------------------------------------------------------------------------
def test_soap_client_session_cache_and_single_flight() -> None:
    server, _, _ = start_mock_server(
        host="127.0.0.1",
        port=0,
        username=TEST_SOAP_USER,
        password=TEST_SOAP_PASS,
        session_ttl_seconds=0.35,
        min_delay=0.0,
        max_delay=0.0,
    )
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/soap"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "soap_cache.json"
            cfg = SOAPConfig(
                url=url,
                username=TEST_SOAP_USER,
                password=TEST_SOAP_PASS,
                timeout_seconds=5.0,
                max_retries=2,
                backoff_base_seconds=0.01,
                cache_ttl_seconds=60.0,
                cache_path=cache_file,
            )
            client = SOAPClient(cfg)

            p1 = client.get_member_details("STH2400074")
            assert p1.plan_name == "Starr Smart Health"
            assert p1.source == "soap"
            assert client.stats.logins == 1

            p2 = client.get_member_details("STH2400074")
            assert p2.source == "cache"
            assert client.stats.cache_hits == 1

            client_reloaded = SOAPClient(cfg)
            p3 = client_reloaded.get_member_details("STH2400074")
            assert p3.source == "cache"
            assert client_reloaded.stats.logins == 0

            time.sleep(0.45)
            results: list[str] = []
            errors: list[Exception] = []

            def worker(pol: str) -> None:
                try:
                    prof = client.get_member_details(pol, use_cache=False)
                    results.append(prof.policy_number)
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [
                threading.Thread(target=worker, args=(pol,))
                for pol in ("STH2401147", "STH2402405", "STH2400222")
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            assert not errors, f"Concurrent SOAP errors: {errors}"
            assert sorted(results) == ["STH2400222", "STH2401147", "STH2402405"]
            assert client.stats.session_refreshes == 1

            # Verify idempotent SubmitClaimDecision & GetClaimStatus (M6 Core v1)
            sub1 = client.submit_claim_decision("CLM-IDEM-1", "partial", 51300, "Cl. 5.1", request_id="req-abc-1")
            sub2 = client.submit_claim_decision("CLM-IDEM-1", "partial", 51300, "Cl. 5.1", request_id="req-abc-1")
            assert sub1["reference_number"] and sub1["reference_number"] == sub2["reference_number"]
            status_res = client.get_claim_status("CLM-IDEM-1")
            assert status_res["reference_number"] == sub1["reference_number"]
            assert status_res["status"] == "PARTIAL"
            assert status_res["payable_amount"] == 51300.0
    finally:
        server.shutdown()


# ---------------------------------------------------------------------------
# 2. SOAPClient Retry/Backoff & Circuit Breaker Test
# ---------------------------------------------------------------------------
def test_soap_retry_and_circuit_breaker() -> None:
    calls = {"count": 0}

    def flaky_transport(url: str, payload: bytes, timeout: float) -> tuple[int, str]:
        calls["count"] += 1
        if calls["count"] == 1:
            return 503, "Service Unavailable"
        if b"<Login" in payload:
            return 200, (
                '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
                "<soap:Body><LoginResponse><session_token>tok-1</session_token></LoginResponse>"
                "</soap:Body></soap:Envelope>"
            )
        return 200, (
            '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
            "<soap:Body><GetMemberDetailsResponse>"
            "<plan_name>Starr Family Floater</plan_name><age>40</age>"
            "<sum_insured>500000</sum_insured><first_policy_start_date>2022-01-01</first_policy_start_date>"
            "</GetMemberDetailsResponse></soap:Body></soap:Envelope>"
        )

    cfg = SOAPConfig(
        url="http://mock/soap",
        username=TEST_SOAP_USER,
        password=TEST_SOAP_PASS,
        max_retries=2,
        backoff_base_seconds=0.0,
        circuit_breaker_threshold=2,
        circuit_breaker_cooldown_seconds=60.0,
    )
    client = SOAPClient(cfg, transport=flaky_transport, sleep_fn=lambda _: None)
    member = client.get_member_details("STH2401147")
    assert member.plan_name == "Starr Family Floater"
    assert client.stats.retries == 1

    def down_transport(url: str, payload: bytes, timeout: float) -> tuple[int, str]:
        return 503, "Down"

    down_client = SOAPClient(cfg, transport=down_transport, sleep_fn=lambda _: None)
    try:
        down_client.get_member_details("STH9999999", use_cache=False)
    except Exception:  # noqa: BLE001
        pass
    assert down_client.circuit_state == "OPEN"
    try:
        down_client.get_member_details("STH9999999", use_cache=False)
        raise AssertionError("Expected SOAPCircuitOpenError")
    except SOAPCircuitOpenError:
        pass


# ---------------------------------------------------------------------------
# 3. Claims Index & Gold Set Loader Test
# ---------------------------------------------------------------------------
def test_claims_loader() -> None:
    index = load_claims_index()
    gold = load_gold_set()
    unique_policies = get_unique_policy_numbers()
    summary = summarize_local_claims()
    assert len(index) == 60
    assert len(gold) == 20
    assert len(unique_policies) > 0
    assert summary["total_claims"] == 60


# ---------------------------------------------------------------------------
# 4. Page Deduplication (Exact Bytes, Normalized Text, Near-Duplicate)
# ---------------------------------------------------------------------------
def test_duplicate_page_detection() -> None:
    pages = [
        PageDocument(
            page_id="p1",
            source_file="scan_01.pdf",
            page_number=1,
            file_type="pdf",
            raw_bytes_hash="hash-a",
            raw_text="Final Hospital Bill Patient Geeta Menon Dengue Fever Total INR 51950",
        ),
        PageDocument(
            page_id="p2",
            source_file="scan_02.pdf",
            page_number=1,
            file_type="pdf",
            raw_bytes_hash="hash-a",
            raw_text="Different text but identical file hash",
        ),
        PageDocument(
            page_id="p3",
            source_file="IMG_01.jpg",
            page_number=1,
            file_type="image",
            raw_bytes_hash="hash-b",
            raw_text="  final hospital bill patient geeta menon dengue fever total inr 51950  ",
        ),
        PageDocument(
            page_id="p4",
            source_file="IMG_02.jpg",
            page_number=1,
            file_type="image",
            raw_bytes_hash="hash-c",
            raw_text="Final Hospital Bill Patient Geeta Menon Dengue Fever Total INR 51950 extra",
        ),
        PageDocument(
            page_id="p5",
            source_file="scan_03.pdf",
            page_number=1,
            file_type="pdf",
            raw_bytes_hash="hash-d",
            raw_text="Discharge Summary Dengue Fever Platelet Count Recovering Well",
        ),
    ]
    unique, dups = deduplicate_pages(pages, similarity_threshold=0.85)
    assert [p.page_id for p in unique] == ["p1", "p5"]
    assert [(p.page_id, p.duplicate_reason) for p in dups] == [
        ("p2", "exact_bytes"),
        ("p3", "normalized_text"),
        ("p4", "near_duplicate_text"),
    ]


# ---------------------------------------------------------------------------
# 5. Document Classification & Structured Entity Extraction Test
# ---------------------------------------------------------------------------
def test_classification_and_extraction() -> None:
    assert classify_document_type("Hospital Final Bill - Total Billed INR 51,950") == "final_bill"
    assert classify_document_type("Discharge Summary Admission Date 21-11-2026 Diagnosis Dengue") == "discharge_summary"
    assert categorize_line_item("Admission kit and toiletries") == "non_payable"
    assert categorize_line_item("Operating Surgeon Fee") == "surgeon_fee"
    assert categorize_line_item("Pharmacy medicines") == "pharmacy"
    assert categorize_line_item("ICU Room Rent") == "icu_rent"

    p_bill = PageDocument(
        page_id="CLM001:bill:p1",
        source_file="scan_01.pdf",
        page_number=1,
        file_type="pdf",
        raw_bytes_hash="b1",
        doc_type="final_bill",
        raw_text=(
            "Final Hospital Bill\n"
            "Patient Name: Geeta Menon\n"
            "Policy Number: STH2400074\n"
            "Admission Date: 21-11-2026\n"
            "Discharge Date: 27-11-2026\n"
            "Diagnosis: Dengue fever\n"
            "Room Rent: 4500/day\n"
            "Nursing Charges: 6000\n"
            "Pharmacy Medicines: 8000\n"
            "Toiletries: 650\n"
            "Total Billed: INR 14650\n"
        ),
    )
    extracted = extract_claim_entities("CLM001", [p_bill])
    assert extracted.patient_name == "Geeta Menon"
    assert extracted.policy_number == "STH2400074"
    assert extracted.admission_date == "2026-11-21"
    assert extracted.discharge_date == "2026-11-27"
    assert extracted.days == 6
    assert extracted.room_rent_per_day == 4500.0
    assert extracted.stated_total_billed == 14650.0
    assert extracted.computed_line_items_total == 14650.0
    assert extracted.extraction_confidence == 1.0


# ---------------------------------------------------------------------------
# 6. Async IngestionQueue Test
# ---------------------------------------------------------------------------
def test_async_ingestion_queue() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        f1 = tmp_path / "bill.txt"
        f1.write_text(
            "Final Hospital Bill\nPatient Name: Dinesh Naidu\nPolicy Number: STH2401147\n"
            "Admission Date: 2026-10-02\nDischarge Date: 2026-10-04\n"
            "Diagnosis: Pneumonia\nNursing Charges: 4000\nTotal Billed: 4000\n",
            encoding="utf-8",
        )
        f1_dup = tmp_path / "bill_copy.txt"
        f1_dup.write_text(f1.read_text(encoding="utf-8"), encoding="utf-8")

        q = IngestionQueue(max_workers=2)
        try:
            j1 = q.submit_claim("CLM002", [f1, f1_dup])
            j2 = q.submit_claim("CLM002B", [f1])
            q.wait_all(timeout=10.0)
            r1 = q.get_job(j1.job_id)
            r2 = q.get_job(j2.job_id)
            assert r1 is not None and r1.status == "completed" and r1.result is not None
            assert len(r1.result.duplicate_page_ids) == 1
            assert r1.result.patient_name == "Dinesh Naidu"
            assert r2 is not None and r2.status == "completed"
        finally:
            q.shutdown()


# ---------------------------------------------------------------------------
# 7. Deterministic Policy Rules Engine Smoke Test (src/rules/engine.py)
# ---------------------------------------------------------------------------
def test_deterministic_rule_math() -> None:
    # Case A: Starr Smart Health, SI 500k -> cap 5,000/day. Actual 7,500/day (ratio 2/3),
    # age 65 (10% co-pay), cataract sub-limit 40,000.
    claim_smart = ExtractedClaimData(
        claim_id="TEST-SMART",
        admission_date="2026-11-10",
        diagnosis="Cataract right eye",
        room_type="normal",
        room_rent_per_day=7500.0,
        days=2,
        line_items=[
            BillLineItem("Room Rent", "room_rent", 15000.0),
            BillLineItem("Nursing & Surgeon", "surgeon_fee", 30000.0),
            BillLineItem("IOL & Pharmacy", "pharmacy", 25000.0),
            BillLineItem("Toiletries & Kit", "non_payable", 1200.0),
        ],
        computed_line_items_total=71200.0,
    )
    member_smart = MemberProfile("STH1", "Starr Smart Health", 65, 500000.0, "2022-01-01", 0.0)
    res = evaluate_claim_rules(claim_smart, member_smart)
    # Room: 10000 + Prop: 20000 + Non-prop: 25000 = 55000 -> Cataract cap 40000 -> 10% co-pay = 36000
    assert res.payable_amount == 36000, res.to_dict()
    assert res.decision == "partial"
    assert res.policy_clauses == ["4.1", "4.2", "4.3", "5.1", "6.1"], res.policy_clauses
    assert len(res.calculation_trace) == 5

    # Case B: Starr Senior Care, within room cap, 20% co-pay
    claim_senior = ExtractedClaimData(
        claim_id="TEST-SENIOR",
        admission_date="2026-11-10",
        diagnosis="Pneumonia",
        room_type="normal",
        room_rent_per_day=4000.0,
        days=3,
        line_items=[
            BillLineItem("Room Rent", "room_rent", 12000.0),
            BillLineItem("Nursing", "nursing", 18000.0),
            BillLineItem("Medicines", "pharmacy", 10000.0),
        ],
        computed_line_items_total=40000.0,
    )
    member_senior = MemberProfile("STH2", "Starr Senior Care", 68, 500000.0, "2021-01-01", 0.0)
    res_senior = evaluate_claim_rules(claim_senior, member_senior)
    assert res_senior.payable_amount == 32000, res_senior.to_dict()
    assert res_senior.decision == "partial"
    assert res_senior.policy_clauses == ["6.1"]

    # Case C: Starr Family Floater, cataract cap 35,000, 0% co-pay
    claim_family = ExtractedClaimData(
        claim_id="TEST-FAMILY",
        admission_date="2026-11-10",
        diagnosis="Cataract left eye",
        room_type="normal",
        room_rent_per_day=5000.0,
        days=1,
        line_items=[
            BillLineItem("Room Rent", "room_rent", 5000.0),
            BillLineItem("Surgeon", "surgeon_fee", 20000.0),
            BillLineItem("IOL Implant", "implants", 20000.0),
        ],
        computed_line_items_total=45000.0,
    )
    member_family = MemberProfile("STH3", "Starr Family Floater", 42, 500000.0, "2022-01-01", 0.0)
    res_family = evaluate_claim_rules(claim_family, member_family)
    assert res_family.payable_amount == 35000
    assert res_family.policy_clauses == ["4.3"]

    # Case D: Initial 30-day waiting period reject (Cl. 3.1) vs Accident exemption
    member_new = MemberProfile("STH4", "Starr Family Floater", 35, 500000.0, "2026-11-01", 0.0)
    res_wait = evaluate_claim_rules(
        ExtractedClaimData(
            claim_id="TEST-WAIT31",
            admission_date="2026-11-10",
            diagnosis="Dengue fever",
            is_accident=False,
            stated_total_billed=25000.0,
        ),
        member_new,
    )
    assert res_wait.decision == "reject" and res_wait.payable_amount == 0 and res_wait.policy_clauses == ["3.1"]

    res_acc = evaluate_claim_rules(
        ExtractedClaimData(
            claim_id="TEST-ACC",
            admission_date="2026-11-10",
            diagnosis="Fracture from road traffic accident",
            is_accident=True,
            stated_total_billed=25000.0,
        ),
        member_new,
    )
    assert res_acc.decision == "approve" and res_acc.payable_amount == 25000

    # Case E: Specific 24-month waiting period (Cl. 3.2) & General Exclusion (Cl. 5.2)
    member_12m = MemberProfile("STH5", "Starr Smart Health", 50, 500000.0, "2025-11-01", 0.0)
    res_spec = evaluate_claim_rules(
        ExtractedClaimData(
            claim_id="TEST-WAIT32",
            admission_date="2026-11-10",
            diagnosis="Knee replacement",
            stated_total_billed=120000.0,
        ),
        member_12m,
    )
    assert res_spec.decision == "reject" and res_spec.policy_clauses == ["3.2"]

    res_excl = evaluate_claim_rules(
        ExtractedClaimData(
            claim_id="TEST-EXCL",
            admission_date="2026-11-10",
            diagnosis="Cosmetic surgery rhinoplasty",
            stated_total_billed=90000.0,
        ),
        member_smart,
    )
    assert res_excl.decision == "reject" and res_excl.policy_clauses == ["5.2"]

    # Case F: Clause 5.1 non-payable threshold (approve <= 5% vs partial > 5%, matching gold_set_20)
    res_minor_np = evaluate_claim_rules(
        ExtractedClaimData(
            claim_id="TEST-CLM017-LIKE",
            admission_date="2026-10-31",
            diagnosis="Fracture of radius",
            room_type="normal",
            room_rent_per_day=4000.0,
            days=3,
            line_items=[
                BillLineItem("Room Rent", "room_rent", 12000.0),
                BillLineItem("Pharmacy", "pharmacy", 119400.0),
                BillLineItem("Admission kit & toiletries", "non_payable", 2050.0),
            ],
            computed_line_items_total=133450.0,
        ),
        member_family,
    )
    assert res_minor_np.decision == "approve" and res_minor_np.payable_amount == 131400
    assert res_minor_np.policy_clauses == ["5.1"]

    res_major_np = evaluate_claim_rules(
        ExtractedClaimData(
            claim_id="TEST-CLM002-LIKE",
            admission_date="2026-10-02",
            diagnosis="Pneumonia",
            room_type="normal",
            room_rent_per_day=4000.0,
            days=2,
            line_items=[
                BillLineItem("Room Rent", "room_rent", 8000.0),
                BillLineItem("Pharmacy", "pharmacy", 21900.0),
                BillLineItem("Attendant charges & toiletries", "non_payable", 3000.0),
            ],
            computed_line_items_total=32900.0,
        ),
        member_family,
    )
    assert res_major_np.decision == "partial" and res_major_np.payable_amount == 29900
    assert res_major_np.policy_clauses == ["5.1"]


# ---------------------------------------------------------------------------
# 8. Fraud & Inconsistency Detection Smoke Test (src/fraud/detector.py)
# ---------------------------------------------------------------------------
def test_fraud_and_inconsistency_detection() -> None:
    # Clean claim -> recommended_action == "none"
    clean_claim = ExtractedClaimData(
        claim_id="CLM-CLEAN",
        patient_name="Geeta Menon",
        policy_number="STH2400074",
        admission_date="2026-11-21",
        discharge_date="2026-11-27",
        line_items=[BillLineItem("Room Rent", "room_rent", 20000.0)],
        stated_total_billed=20000.0,
        computed_line_items_total=20000.0,
        pages=[
            PageDocument(
                page_id="CLM-CLEAN:p1",
                source_file="bill.pdf",
                page_number=1,
                file_type="pdf",
                raw_bytes_hash="unique-hash-1",
                doc_type="final_bill",
                raw_text="Final Bill\nPatient Name: Geeta Menon\nPolicy Number: STH2400074\nRoom Rent: 20000",
            )
        ],
    )
    member = MemberProfile("STH2400074", "Starr Smart Health", 42, 500000.0, "2022-01-01", 0.0)
    idx = CrossClaimIndex()
    rep_clean = detect_fraud_and_inconsistencies(clean_claim, member=member, cross_claim_index=idx)
    assert rep_clean.recommended_action == "none"

    # Inconsistent dates + bill total mismatch + patient name mismatch -> "query" (Cl. 7.4)
    bad_claim = ExtractedClaimData(
        claim_id="CLM-BAD",
        patient_name="Geeta Menon",
        policy_number="STH2400074",
        admission_date="2026-11-27",
        discharge_date="2026-11-21",
        line_items=[BillLineItem("Room Rent", "room_rent", 20000.0)],
        stated_total_billed=35000.0,
        computed_line_items_total=20000.0,
        pages=[
            PageDocument(
                page_id="CLM-BAD:p1",
                source_file="bill.pdf",
                page_number=1,
                file_type="pdf",
                raw_bytes_hash="unique-hash-2",
                doc_type="final_bill",
                raw_text="Final Bill\nPatient Name: Geeta Menon\nPolicy Number: STH2400074",
            ),
            PageDocument(
                page_id="CLM-BAD:p2",
                source_file="ds.pdf",
                page_number=1,
                file_type="pdf",
                raw_bytes_hash="unique-hash-3",
                doc_type="discharge_summary",
                raw_text="Discharge Summary\nPatient Name: Rajesh Kumar\nPolicy Number: STH2400074",
            ),
        ],
    )
    rep_bad = detect_fraud_and_inconsistencies(bad_claim, member=member, cross_claim_index=idx)
    codes = {s.code for s in rep_bad.signals}
    assert rep_bad.recommended_action == "query"
    assert "7.4" in rep_bad.policy_clauses
    assert {"DISCHARGE_BEFORE_ADMISSION", "BILL_TOTAL_MISMATCH", "PATIENT_NAME_MISMATCH"} <= codes

    # Cross-claim reused bill -> "reject" (Cl. 7.4)
    reused_claim = ExtractedClaimData(
        claim_id="CLM-REUSED",
        patient_name="Other Person",
        policy_number="STH2401147",
        pages=[
            PageDocument(
                page_id="CLM-REUSED:p1",
                source_file="bill_copy.pdf",
                page_number=1,
                file_type="pdf",
                raw_bytes_hash="unique-hash-1",
                doc_type="final_bill",
                raw_text="Final Bill\nPatient Name: Geeta Menon\nPolicy Number: STH2400074\nRoom Rent: 20000",
            )
        ],
    )
    rep_reused = detect_fraud_and_inconsistencies(reused_claim, cross_claim_index=idx)
    assert rep_reused.recommended_action == "reject"
    assert "CROSS_CLAIM_REUSED_DOCUMENT" in {s.code for s in rep_reused.signals}


# ---------------------------------------------------------------------------
# 9. Reasoning Guardrail, Immutable Audit Log & End-to-End Pipeline Test
# ---------------------------------------------------------------------------
def test_reasoning_audit_and_pipeline() -> None:
    server, _, _ = start_mock_server(
        host="127.0.0.1",
        port=0,
        username=TEST_SOAP_USER,
        password=TEST_SOAP_PASS,
        session_ttl_seconds=30.0,
        min_delay=0.0,
        max_delay=0.0,
    )
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/soap"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            audit_path = Path(tmp) / "audit_log.jsonl"
            audit_log = ImmutableAuditLog(audit_path)
            soap = SOAPClient(
                SOAPConfig(url=url, username=TEST_SOAP_USER, password=TEST_SOAP_PASS, backoff_base_seconds=0.0)
            )

            class GoodLLM:
                def generate_reason(self, facts: dict[str, Any]) -> str:
                    return f"Partial approval under clauses {', '.join(facts['policy_clauses'])}."

            class BadLLM:
                def generate_reason(self, facts: dict[str, Any]) -> str:
                    return "Looks fine, approved without citing clauses."

            claim = ExtractedClaimData(
                claim_id="CLM-E2E",
                patient_name="Geeta Menon",
                policy_number="STH2400074",
                admission_date="2026-11-21",
                discharge_date="2026-11-27",
                diagnosis="Dengue fever",
                room_type="normal",
                room_rent_per_day=4500.0,
                days=2,
                line_items=[
                    BillLineItem("Room Rent", "room_rent", 9000.0),
                    BillLineItem("Pharmacy", "pharmacy", 12000.0),
                    BillLineItem("Toiletries", "non_payable", 1500.0),
                ],
                stated_total_billed=22500.0,
                computed_line_items_total=22500.0,
            )

            # Good LLM preserves required clauses
            pipe_good = ClaimsCopilotPipeline(soap, audit_log, llm_provider=GoodLLM())
            res_good = pipe_good.adjudicate(claim)
            assert res_good.decision == "partial"
            assert res_good.payable_amount == 21000
            assert res_good.policy_clauses == ["5.1"]
            assert res_good.generated_by == "llm_grounded"
            assert res_good.guardrail_passed is True

            # Bad LLM drops clause citation -> guardrail falls back deterministically
            rule_ev = evaluate_claim_rules(claim, soap.get_member_details("STH2400074"))
            fraud_rep = detect_fraud_and_inconsistencies(claim)
            res_bad = synthesize_adjudication(rule_ev, fraud_rep, "aud-test", llm_provider=BadLLM())
            assert res_bad.guardrail_passed is False
            assert res_bad.generated_by == "deterministic_template"
            assert res_bad.payable_amount == 21000

            # Officer override appends without destroying history
            pipe_good.record_officer_override(
                claim_id="CLM-E2E",
                officer_id="officer@starrhealth.local",
                previous_decision=res_good.decision,
                previous_payable=res_good.payable_amount,
                new_decision="approve",
                new_payable=21000.0,
                note="Verified non-payable waiver exception",
                policy_clauses=["5.1"],
            )
            ok, err = audit_log.verify_integrity()
            assert ok and err is None
            assert len(audit_log.read_events("CLM-E2E")) == 2

            # Tampering with JSONL breaks hash chain verification
            tampered = audit_path.read_text(encoding="utf-8").replace("21000", "99999", 1)
            audit_path.write_text(tampered, encoding="utf-8")
            ok_after, err_after = audit_log.verify_integrity()
            assert not ok_after and err_after is not None
    finally:
        server.shutdown()


# ---------------------------------------------------------------------------
# 10. Officer Workbench API & Incognito Cookie Auth Smoke Test
# ---------------------------------------------------------------------------
def test_workbench_api_and_incognito_auth() -> None:
    import json
    import urllib.error
    import urllib.request

    with tempfile.TemporaryDirectory() as tmp:
        audit_path = Path(tmp) / "workbench_audit.jsonl"
        admin_user = "officer@starrhealth.local"
        admin_pass = secrets.token_hex(8)
        app = WorkbenchApp(
            audit_log_path=audit_path,
            admin_user=admin_user,
            admin_password=admin_pass,
            session_secret=secrets.token_hex(16),
        )
        server = start_workbench_server(host="127.0.0.1", port=0, app=app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            # 1. HTML loads without auth
            with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
                html = resp.read().decode("utf-8")
                assert resp.status == 200 and "Starr Health Claims Copilot" in html

            # 2. Protected endpoint rejects unauthenticated incognito request
            try:
                urllib.request.urlopen(f"{base}/api/claims", timeout=5)
                raise AssertionError("Expected 401 on unauthenticated /api/claims")
            except urllib.error.HTTPError as exc:
                assert exc.code == 401

            # 3. Login returns HttpOnly SameSite=Lax cookie
            login_req = urllib.request.Request(
                f"{base}/api/login",
                data=json.dumps({"username": admin_user, "password": admin_pass}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(login_req, timeout=5) as resp:
                set_cookie = resp.headers.get("Set-Cookie", "")
                assert "HttpOnly" in set_cookie and "SameSite=Lax" in set_cookie
                cookie_header = set_cookie.split(";", 1)[0]

            # 4. Authenticated /api/claims returns all 60 claims
            claims_req = urllib.request.Request(f"{base}/api/claims", headers={"Cookie": cookie_header})
            with urllib.request.urlopen(claims_req, timeout=5) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                assert len(payload["claims"]) == 60

            # 5. Officer override persists and keeps audit chain valid
            ov_req = urllib.request.Request(
                f"{base}/api/claims/CLM001/override",
                data=json.dumps(
                    {
                        "decision": "approve",
                        "payable_amount": 51300,
                        "policy_clauses": ["5.1"],
                        "note": "Audit smoke test override",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json", "Cookie": cookie_header},
                method="POST",
            )
            with urllib.request.urlopen(ov_req, timeout=5) as resp:
                assert resp.status == 200

            audit_req = urllib.request.Request(f"{base}/api/audit", headers={"Cookie": cookie_header})
            with urllib.request.urlopen(audit_req, timeout=5) as resp:
                audit = json.loads(resp.read().decode("utf-8"))
                assert audit["integrity_ok"] is True
                assert len(audit["events"]) == 1

            # 6. Bonus: Single-claim grounded officer chat
            chat_req = urllib.request.Request(
                f"{base}/api/claims/CLM001/chat",
                data=json.dumps({"question": "Why this payout and which clauses apply?"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Cookie": cookie_header},
                method="POST",
            )
            with urllib.request.urlopen(chat_req, timeout=5) as resp:
                chat = json.loads(resp.read().decode("utf-8"))
                assert resp.status == 200 and chat["claim_id"] == "CLM001"
                assert "5.1" in chat["answer"]
                assert chat["grounded_on"] == "deterministic_snapshot"

            # 7. Metrics include avg_tat_seconds key
            met_req = urllib.request.Request(f"{base}/api/metrics", headers={"Cookie": cookie_header})
            with urllib.request.urlopen(met_req, timeout=5) as resp:
                met = json.loads(resp.read().decode("utf-8"))
                assert "avg_tat_seconds" in met and "adjudicated_count" in met
        finally:
            server.shutdown()


# ---------------------------------------------------------------------------
# 11. M7 Client Change Request: v1/v2, Day-Care, Non-Network 15% (30% Cap) & Eval Hook
# ---------------------------------------------------------------------------
def test_m7_v2_rules_and_eval_hook() -> None:
    import json
    import urllib.request

    # 1. v1 (2026-12-31) remains unchanged even for same-day + non-network
    member_senior = MemberProfile("STH-SEN", "Starr Senior Care", 68, 500000.0, "2020-01-01", 0.0)
    claim_v1 = ExtractedClaimData(
        claim_id="M7-V1",
        admission_date="2026-12-31",
        discharge_date="2026-12-31",
        diagnosis="Pneumonia",
        room_type="normal",
        room_rent_per_day=10000.0,
        days=1,
        network=False,
        line_items=[
            BillLineItem("Room Rent", "room_rent", 10000.0),
            BillLineItem("Nursing", "nursing", 20000.0),
        ],
        computed_line_items_total=30000.0,
    )
    res_v1 = evaluate_claim_rules(claim_v1, member_senior)
    assert res_v1.rules_version == "v1"
    assert "4.1" in res_v1.policy_clauses and "4.2" in res_v1.policy_clauses
    assert res_v1.non_network_copay_rate == 0.0

    # 2. v2 day-care (same-day) bypasses Cl. 4.1 & 4.2, keeps Cl. 5.1 & 4.3 & co-pay
    claim_v2_dc = ExtractedClaimData(
        claim_id="M7-V2-DC",
        admission_date="2027-01-01",
        discharge_date="2027-01-01",
        diagnosis="Cataract surgery",
        room_type="normal",
        room_rent_per_day=12000.0,
        days=1,
        network=True,
        line_items=[
            BillLineItem("Room Rent", "room_rent", 12000.0),
            BillLineItem("Surgeon Fee", "surgeon_fee", 40000.0),
            BillLineItem("Toiletries", "non_payable", 1000.0),
        ],
        computed_line_items_total=53000.0,
    )
    res_dc = evaluate_claim_rules(claim_v2_dc, member_senior)
    assert res_dc.rules_version == "v2"
    assert res_dc.claim_type == "daycare"
    assert "4.1" not in res_dc.policy_clauses and "4.2" not in res_dc.policy_clauses
    assert res_dc.policy_clauses == ["4.3", "5.1", "6.1"], res_dc.policy_clauses
    # 52000 -> cataract cap 30000 -> Senior 20% co-pay = 24000
    assert res_dc.payable_amount == 24000, res_dc.to_dict()
    assert any("daycare" in r.lower() for r in res_dc.reasons)

    # 3. v2 non-network Senior Care: 20% + 15% = 35% -> capped at 30% (50,000 -> 35,000)
    claim_v2_nn = ExtractedClaimData(
        claim_id="M7-V2-NN-SEN",
        admission_date="2027-01-05",
        discharge_date="2027-01-07",
        diagnosis="Pneumonia",
        room_type="normal",
        room_rent_per_day=5000.0,
        days=2,
        network=False,
        line_items=[
            BillLineItem("Room Rent", "room_rent", 10000.0),
            BillLineItem("Pharmacy", "pharmacy", 40000.0),
        ],
        computed_line_items_total=50000.0,
    )
    res_nn = evaluate_claim_rules(claim_v2_nn, member_senior)
    assert res_nn.rules_version == "v2"
    assert res_nn.combined_copay_rate == 0.30
    assert res_nn.payable_amount == 35000, res_nn.to_dict()

    # 4. Exact official HTTP contract: POST /api/eval/claims -> {"status_url"}, GET status_url,
    #    ENABLE_EVAL_HOOK=false -> 404, and officer network=false re-run.
    with tempfile.TemporaryDirectory() as tmp:
        admin_user = "officer@starrhealth.local"
        admin_pass = secrets.token_hex(8)
        app_disabled = WorkbenchApp(
            audit_log_path=Path(tmp) / "m7_disabled.jsonl",
            admin_user=admin_user,
            admin_password=admin_pass,
            session_secret=secrets.token_hex(16),
            enable_eval_hook=False,
        )
        srv_dis = start_workbench_server(host="127.0.0.1", port=0, app=app_disabled)
        td = threading.Thread(target=srv_dis.serve_forever, daemon=True)
        td.start()
        try:
            import urllib.error
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{srv_dis.server_address[1]}/api/eval/claims", timeout=5)
                raise AssertionError("Expected 404 when ENABLE_EVAL_HOOK is false")
            except urllib.error.HTTPError as exc:
                assert exc.code == 404
        finally:
            srv_dis.shutdown()
            app_disabled.shutdown()

        app = WorkbenchApp(
            audit_log_path=Path(tmp) / "m7_audit.jsonl",
            admin_user=admin_user,
            admin_password=admin_pass,
            session_secret=secrets.token_hex(16),
            enable_eval_hook=True,
        )
        server = start_workbench_server(host="127.0.0.1", port=0, app=app)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            payload = {
                "claim_id": "M7-HTTP-1",
                "policy_number": "STH-SMART-65",
                "patient_name": "Test Patient",
                "admission_date": "2027-01-10",
                "discharge_date": "2027-01-12",
                "diagnosis": "Pneumonia",
                "network": "unknown",
                "files": [],
                "member": {
                    "plan_name": "Starr Smart Health",
                    "age": 65,
                    "sum_insured": 500000,
                    "first_policy_start_date": "2020-01-01",
                },
                "line_items": [{"description": "Pharmacy", "category": "pharmacy", "amount": 40000}],
            }
            req = urllib.request.Request(
                f"{base}/api/eval/claims",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 202
                accepted = json.loads(resp.read().decode("utf-8"))
                status_url = accepted["status_url"]
                assert status_url == "/api/eval/claims/M7-HTTP-1"

            # Poll GET status_url until ready
            polled: dict[str, Any] = {}
            for _ in range(50):
                with urllib.request.urlopen(f"{base}{status_url}", timeout=5) as resp:
                    polled = json.loads(resp.read().decode("utf-8"))
                    if polled["status"] == "ready":
                        break
                time.sleep(0.02)

            assert polled["status"] == "ready", polled
            res_body = polled["result"]
            assert res_body["claim_type"] == "inpatient"
            assert res_body["payable_amount"] == 36000
            assert set(res_body["fields"].keys()) == {
                "patient_name",
                "admission_date",
                "discharge_date",
                "diagnosis",
                "total_billed",
            }
            assert isinstance(res_body["fraud_flags"], list)

            # Officer logs in and sets network=false -> re-runs (10% + 15% = 25% -> 30000)
            login_req = urllib.request.Request(
                f"{base}/api/login",
                data=json.dumps({"username": admin_user, "password": admin_pass}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(login_req, timeout=5) as resp:
                cookie = resp.headers.get("Set-Cookie", "").split(";", 1)[0]

            net_req = urllib.request.Request(
                f"{base}/api/claims/M7-HTTP-1/network",
                data=json.dumps({"network": False}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Cookie": cookie},
                method="POST",
            )
            with urllib.request.urlopen(net_req, timeout=5) as resp:
                rerun = json.loads(resp.read().decode("utf-8"))
                assert rerun["rules_version"] == "v2"
                assert rerun["network"] is False
                assert rerun["payable_amount"] == 30000, rerun
        finally:
            server.shutdown()
            app.shutdown()


# ---------------------------------------------------------------------------
# 12. Bonus: Handwritten Hindi / Devanagari OCR Normalization & Postgres Fallback
# ---------------------------------------------------------------------------
def test_hindi_ocr_and_postgres_fallback() -> None:
    raw_hi = (
        "डिस्चार्ज सारांश\n"
        "मरीज का नाम: Ramesh Verma\n"
        "Policy Number: STH2400074\n"
        "भर्ती तिथि: 2027-01-15\n"
        "छुट्टी तिथि: 2027-01-15\n"
        "निदान: मोतियाबिंद\n"
        "डे केयर प्रक्रिया\n"
    )
    norm = normalize_hindi_terms(raw_hi)
    assert "Cataract" in norm and "day care" in norm and "Discharge Summary" in norm

    page = PageDocument(
        page_id="CLM-HI:p1",
        source_file="hindi_rx.jpg",
        page_number=1,
        file_type="image",
        raw_bytes_hash="hi-hash-1",
        raw_text=raw_hi,
    )
    ex = extract_claim_entities("CLM-HI", [page])
    assert ex.patient_name == "Ramesh Verma"
    assert ex.admission_date == "2027-01-15"
    assert ex.discharge_date == "2027-01-15"
    assert "cataract" in (ex.diagnosis or "").lower()
    assert ex.field_sources.get("diagnosis") == "hindi_rx.jpg"

    member = MemberProfile("STH2400074", "Starr Smart Health", 52, 500000.0, "2022-01-01", 0.0)
    ex.line_items = [
        BillLineItem("Room Rent", "room_rent", 12000.0),
        BillLineItem("Surgeon Fee", "surgeon_fee", 38000.0),
    ]
    ex.computed_line_items_total = 50000.0
    ex.room_rent_per_day = 12000.0
    ex.days = 1
    res = evaluate_claim_rules(ex, member)
    assert res.rules_version == "v2" and res.claim_type == "daycare"
    assert res.payable_amount == 40000  # Cataract cap, Cl. 4.1/4.2 bypassed

    # PostgresStore cleanly falls back when DATABASE_URL is sqlite / empty
    pg = PostgresStore(database_url="sqlite:///./data/local.db")
    assert pg.enabled is False
    pg.save_eval_job("TEST", {"status": "ready", "result": None})  # no-op, never crashes
    assert pg.load_eval_job("TEST") is None


def main() -> None:
    tests = [
        ("SOAPClient Session Expiry, Cache & Single-Flight", test_soap_client_session_cache_and_single_flight),
        ("SOAPClient Retry/Backoff & Circuit Breaker", test_soap_retry_and_circuit_breaker),
        ("Claims Index & Gold Set Loader", test_claims_loader),
        ("Page Deduplication (Exact, Norm, Near-Duplicate)", test_duplicate_page_detection),
        ("Document Classification & Entity Extraction", test_classification_and_extraction),
        ("Async IngestionQueue", test_async_ingestion_queue),
        ("Deterministic Rule Math", test_deterministic_rule_math),
        ("Fraud & Inconsistency Detection (Cl. 7.4)", test_fraud_and_inconsistency_detection),
        ("Reasoning Guardrail, Audit Log & E2E Pipeline", test_reasoning_audit_and_pipeline),
        ("Officer Workbench API & Incognito Auth", test_workbench_api_and_incognito_auth),
        ("M7 v2 Rules, Day-Care, Non-Network & Eval Hook", test_m7_v2_rules_and_eval_hook),
        ("Hindi/Devanagari OCR & Postgres Fallback", test_hindi_ocr_and_postgres_fallback),
    ]
    print("Running Starr Health Claims Copilot Sandbox Smoke Tests...")
    for name, fn in tests:
        fn()
        print(f"  [PASS] {name}")
    print(f"All {len(tests)} smoke tests passed.")


if __name__ == "__main__":
    main()
