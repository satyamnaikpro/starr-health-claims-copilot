"""Fraud, tampering, and cross-document inconsistency detector (Clause 7.4).

Checks:
1. Within-claim duplicate bills/pages and cross-claim reused documents.
2. Discharge date before admission date.
3. Stated bill total mismatch vs computed sum of itemized line items.
4. Conflicting patient names, policy numbers, or dates across pages.
5. Tampering / metadata anomaly signals (e.g., negative line items, altered PDF metadata).
"""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime

from src.adapters.soap.models import MemberProfile
from src.fraud.models import FraudReport, FraudSignal
from src.ingestion.dedup import normalize_text
from src.ingestion.models import ExtractedClaimData

_SEVERITY_RANK = {"none": 0, "info": 0, "query": 1, "reject": 2}


def _parse_date(raw: str | None) -> date | None:
    if not raw:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw.strip(), fmt).date()
        except ValueError:
            continue
    return None


def _text_hash(text: str) -> str:
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


_PLACEHOLDER_NAMES = {
    "not mentioned", "not found", "n/a", "na", "none", "unknown", "nil",
    "not specified", "not available", "not stated", "not visible", "rs", "inr",
}


def _norm_name(name: str) -> str:
    cleaned = re.sub(r"\s+", " ", re.sub(r"[^a-z\s]", "", name.lower())).strip()
    if cleaned in _PLACEHOLDER_NAMES or cleaned.startswith("not "):
        return ""
    return cleaned


class CrossClaimIndex:
    """In-memory index tracking page byte/text fingerprints across claims."""

    def __init__(self) -> None:
        self._byte_hash_to_claim: dict[str, str] = {}
        self._text_hash_to_claim: dict[str, str] = {}

    def register_and_find_overlaps(self, claim: ExtractedClaimData) -> list[dict[str, str]]:
        overlaps: list[dict[str, str]] = []
        for page in claim.pages:
            if page.is_duplicate:
                continue
            if page.raw_bytes_hash:
                owner = self._byte_hash_to_claim.get(page.raw_bytes_hash)
                if owner and owner != claim.claim_id:
                    overlaps.append(
                        {
                            "page_id": page.page_id,
                            "doc_type": page.doc_type,
                            "other_claim_id": owner,
                            "match_type": "exact_bytes",
                        }
                    )
                else:
                    self._byte_hash_to_claim[page.raw_bytes_hash] = claim.claim_id

            if page.raw_text and len(page.raw_text.strip()) >= 30:
                th = _text_hash(page.raw_text)
                owner = self._text_hash_to_claim.get(th)
                if owner and owner != claim.claim_id:
                    if not any(o["page_id"] == page.page_id for o in overlaps):
                        overlaps.append(
                            {
                                "page_id": page.page_id,
                                "doc_type": page.doc_type,
                                "other_claim_id": owner,
                                "match_type": "normalized_text",
                            }
                        )
                else:
                    self._text_hash_to_claim[th] = claim.claim_id
        return overlaps


def _extract_distinct_values(claim: ExtractedClaimData, pattern: str) -> set[str]:
    values: set[str] = set()
    for page in claim.pages:
        if page.is_duplicate or not page.raw_text:
            continue
        for m in re.finditer(pattern, page.raw_text, re.IGNORECASE):
            val = m.group(1).strip().splitlines()[0].strip()
            if val:
                values.add(val)
    return values


def detect_fraud_and_inconsistencies(
    claim: ExtractedClaimData,
    member: MemberProfile | None = None,
    cross_claim_index: CrossClaimIndex | None = None,
    total_tolerance_inr: float = 5.0,
) -> FraudReport:
    """Run all Clause 7.4 fraud, tampering, and consistency checks on a claim."""
    signals: list[FraudSignal] = []

    # 1. Within-claim duplicate pages (note: duplicate final_bill warrants officer review).
    if claim.duplicate_page_ids:
        dup_bills = [
            p.page_id for p in claim.pages if p.is_duplicate and p.doc_type == "final_bill"
        ]
        if dup_bills:
            signals.append(
                FraudSignal(
                    code="DUPLICATE_BILL_WITHIN_CLAIM",
                    severity="info",
                    clause="7.4",
                    message="Duplicate bill page detected and deduplicated",
                    evidence={"duplicate_bill_pages": dup_bills},
                )
            )
        else:
            signals.append(
                FraudSignal(
                    code="DUPLICATE_PAGES_DEDUPLICATED",
                    severity="info",
                    clause="7.4",
                    message="Duplicate supporting pages detected and deduplicated",
                    evidence={"duplicate_page_ids": list(claim.duplicate_page_ids)},
                )
            )

    # 2. Cross-claim reused documents / bills.
    if cross_claim_index is not None:
        overlaps = cross_claim_index.register_and_find_overlaps(claim)
        for ov in overlaps:
            is_bill = ov["doc_type"] == "final_bill"
            signals.append(
                FraudSignal(
                    code="CROSS_CLAIM_REUSED_DOCUMENT",
                    severity="reject" if is_bill else "query",
                    clause="7.4",
                    message=(
                        f"Reused {ov['doc_type']} matches another claim "
                        f"({ov['other_claim_id']}) (clause 7.4)"
                    ),
                    evidence=ov,
                )
            )

    # 3. Discharge date before admission date.
    admit_dt = _parse_date(claim.admission_date)
    disch_dt = _parse_date(claim.discharge_date)
    if admit_dt and disch_dt and disch_dt < admit_dt:
        signals.append(
            FraudSignal(
                code="DISCHARGE_BEFORE_ADMISSION",
                severity="query",
                clause="7.4",
                message="Discharge date before admission date on documents (clause 7.4)",
                evidence={
                    "admission_date": admit_dt.isoformat(),
                    "discharge_date": disch_dt.isoformat(),
                },
            )
        )

    # 4. Stated bill total mismatch vs computed sum of line items.
    if (
        claim.stated_total_billed is not None
        and claim.line_items
        and abs(claim.stated_total_billed - claim.computed_line_items_total) > total_tolerance_inr
    ):
        signals.append(
            FraudSignal(
                code="BILL_TOTAL_MISMATCH",
                severity="query",
                clause="7.4",
                message="Bill total does not match its line items (clause 7.4)",
                evidence={
                    "stated_total_billed": claim.stated_total_billed,
                    "computed_line_items_total": claim.computed_line_items_total,
                    "difference": round(
                        claim.stated_total_billed - claim.computed_line_items_total, 2
                    ),
                },
            )
        )

    # 5. Cross-document patient name mismatch.
    raw_names = _extract_distinct_values(
        claim, r"(?:patient(?:\s*name)?|insured\s*name|member\s*name)\s*[:\-]\s*([A-Za-z][A-Za-z .]{1,50})"
    )
    norm_names = {_norm_name(n) for n in raw_names if _norm_name(n)}
    if len(norm_names) > 1:
        signals.append(
            FraudSignal(
                code="PATIENT_NAME_MISMATCH",
                severity="query",
                clause="7.4",
                message="Patient name differs across claim documents (clause 7.4)",
                evidence={"names_found": sorted(raw_names)},
            )
        )

    # 6. Cross-document policy number mismatch (and vs SOAP member record).
    policy_nums = {
        p.upper()
        for p in _extract_distinct_values(
            claim, r"(?:policy(?:\s*(?:no|number))?)\s*[:\-]\s*(STH\d{6,10})"
        )
    }
    if member and member.policy_number:
        if policy_nums and member.policy_number.upper() not in policy_nums:
            signals.append(
                FraudSignal(
                    code="POLICY_NUMBER_MISMATCH",
                    severity="query",
                    clause="7.4",
                    message="Policy number on documents does not match core record (clause 7.4)",
                    evidence={
                        "soap_policy_number": member.policy_number,
                        "document_policy_numbers": sorted(policy_nums),
                    },
                )
            )
    if len(policy_nums) > 1:
        signals.append(
            FraudSignal(
                code="MULTIPLE_POLICY_NUMBERS",
                severity="query",
                clause="7.4",
                message="Multiple conflicting policy numbers on documents (clause 7.4)",
                evidence={"document_policy_numbers": sorted(policy_nums)},
            )
        )

    # 7. Tampering / metadata anomaly checks.
    for item in claim.line_items:
        if item.amount < 0:
            signals.append(
                FraudSignal(
                    code="NEGATIVE_LINE_ITEM_AMOUNT",
                    severity="query",
                    clause="7.4",
                    message="Negative amount detected on itemized bill (clause 7.4)",
                    evidence={"description": item.description, "amount": item.amount},
                )
            )
    for page in claim.pages:
        if page.metadata.get("tampered") or page.metadata.get("modified_after_issue"):
            signals.append(
                FraudSignal(
                    code="DOCUMENT_METADATA_TAMPERING",
                    severity="query",
                    clause="7.4",
                    message=f"Document metadata indicates possible alteration in {page.source_file} (clause 7.4)",
                    evidence={"page_id": page.page_id, "metadata": page.metadata},
                )
            )

    # Roll up highest severity into recommended_action.
    recommended = "none"
    clauses: set[str] = set()
    reasons: list[str] = []
    for sig in signals:
        if _SEVERITY_RANK.get(sig.severity, 0) > _SEVERITY_RANK.get(recommended, 0):
            recommended = sig.severity
        if sig.severity in {"query", "reject"}:
            clauses.add(sig.clause)
            reasons.append(sig.message)

    return FraudReport(
        claim_id=claim.claim_id,
        recommended_action=recommended,
        signals=signals,
        policy_clauses=sorted(clauses),
        reasons=reasons,
    )
