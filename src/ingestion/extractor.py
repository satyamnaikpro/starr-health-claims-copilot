"""Document classification, line-item categorization, and OCR entity extraction.

Uses deterministic keyword/regex parsing for structured extraction and provides
a clean OCRProvider protocol so Vision/OCR APIs (Gemini Vision, Tesseract, etc.)
can be plugged in via environment variables without changing pipeline code.
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Protocol

from src.ingestion.models import BillLineItem, ExtractedClaimData, PageDocument

# Hindi (Devanagari) -> English medical/billing normalization for Bonus handwritten Hindi support.
HINDI_TERM_MAP: dict[str, str] = {
    "मोतियाबिंद": "Cataract",
    "डेंगू बुखार": "Dengue fever",
    "डेंगू": "Dengue fever",
    "टायफाइड": "Typhoid fever",
    "निमोनिया": "Pneumonia",
    "गुर्दे की पथरी": "Kidney stones",
    "पथरी": "Kidney stones",
    "हर्निया": "Inguinal hernia",
    "घुटने का प्रत्यारोपण": "Knee replacement",
    "डे केयर": "day care",
    "दवाइयाँ": "Pharmacy",
    "दवाई": "Pharmacy",
    "दवाएं": "Pharmacy",
    "जांच": "Diagnostics",
    "नर्सिंग": "Nursing charges",
    "कमरा किराया": "Room rent",
    "डिस्चार्ज सारांश": "Discharge Summary",
    "पर्ची": "Prescription",
    "अंतिम बिल": "Final Bill",
    "निदान": "Diagnosis",
    "मरीज का नाम": "Patient Name",
    "भर्ती तिथि": "Admission Date",
    "छुट्टी तिथि": "Discharge Date",
    "कुल राशि": "Total Billed",
    "दस्ताने": "Gloves",
    "प्रसाधन सामग्री": "Toiletries",
}


def normalize_hindi_terms(text: str) -> str:
    """Annotate common Devanagari medical & billing terms with English equivalents."""
    if not text:
        return text
    out = text
    # Replace longest terms first so compound phrases match cleanly.
    for hi, en in sorted(HINDI_TERM_MAP.items(), key=lambda kv: -len(kv[0])):
        if hi in out and en.lower() not in out.lower():
            out = out.replace(hi, f"{hi} ({en})")
    return out


DOC_TYPE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "final_bill": ("final bill", "hospital bill", "invoice", "total billed", "bill total", "net payable", "charges"),
    "discharge_summary": ("discharge summary", "admission date", "discharge date", "diagnosis", "clinical summary"),
    "prescription": ("prescription", "rx", "tablet", "capsule", "dosage", "dr.", "take "),
    "lab_report": ("lab report", "pathology", "haematology", "blood test", "platelet", "reference range", "investigation"),
    "member_id": ("member id", "policy number", "insured name", "sum insured", "starr health", "health card"),
}

NON_PAYABLE_KEYWORDS: tuple[str, ...] = (
    "admission kit",
    "toiletries",
    "toiletry",
    "attendant charge",
    "attendant fee",
    "attendant diet",
    "diet for attendant",
    "diet charges for attendant",
    "documentation charge",
    "documentation fee",
    "gloves",
    "telephone",
    "phone charge",
    "cosmetic",
    "registration fee",
    "mrd charge",
)

LINE_ITEM_CATEGORY_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("non_payable", NON_PAYABLE_KEYWORDS),
    ("icu_rent", ("icu rent", "icu room", "icu charge", "intensive care room", "icu bed")),
    ("room_rent", ("room rent", "room charge", "ward charge", "bed charge", "deluxe room", "private room", "semi private")),
    ("nursing", ("nursing", "nurse charge")),
    ("anaesthetist_fee", ("anaesthetist", "anesthetist", "anaesthesia", "anesthesia")),
    ("surgeon_fee", ("surgeon", "surgery fee", "operating surgeon")),
    ("ot_charges", ("ot charge", "operation theatre", "operating theatre", "ot room")),
    ("doctor_fee", ("doctor visit", "doctor fee", "consultation", "physician fee", "visit charge")),
    ("implants", ("implant", "iol", "intraocular lens", "stent", "prosthesis")),
    ("pharmacy", ("pharmacy", "medicine", "medicines", "drug", "injection", "iv fluid")),
    ("consumables", ("consumable", "syringe", "catheter", "dressing", "bandage", "disposable")),
    ("diagnostics", ("diagnostic", "laboratory", "lab charge", "x-ray", "xray", "ct scan", "mri", "ultrasound", "ecg")),
]


class OCRProvider(Protocol):
    """Pluggable OCR / Vision provider interface."""

    def extract_text(self, file_path: Path, page_number: int = 1) -> str: ...


class LocalTextOCRProvider:
    """Offline/sandbox OCR provider for `.txt` fixtures or embedded text fallback."""

    def extract_text(self, file_path: Path, page_number: int = 1) -> str:
        if file_path.suffix.lower() in {".txt", ".md", ".json"}:
            return file_path.read_text(encoding="utf-8", errors="replace")
        return ""


def classify_document_type(text: str) -> str:
    """Classify a claim page into a document type via keyword scoring."""
    lower = (text or "").lower()
    best_type = "unknown"
    best_score = 0
    for doc_type, keywords in DOC_TYPE_KEYWORDS.items():
        score = sum(1 for kw in keywords if kw in lower)
        if score > best_score:
            best_score = score
            best_type = doc_type
    return best_type


def categorize_line_item(description: str) -> str:
    """Map a raw hospital bill line description to a canonical rule category."""
    lower = (description or "").lower()
    for category, keywords in LINE_ITEM_CATEGORY_RULES:
        if any(kw in lower for kw in keywords):
            return category
    return "other"


def _parse_amount(raw: str) -> float:
    cleaned = re.sub(r"[^0-9.]", "", raw)
    return float(cleaned) if cleaned else 0.0


def _parse_date(raw: str | None) -> str | None:
    if not raw:
        return None
    raw = raw.strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(raw, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return raw


_PLACEHOLDER_VALUES = {"not mentioned", "not found", "n/a", "na", "none", "unknown", "-", "nil", "not specified", "not available"}


def _is_placeholder(val: str | None) -> bool:
    return not val or val.strip().lower().rstrip(".") in _PLACEHOLDER_VALUES


def extract_claim_entities(claim_id: str, pages: list[PageDocument]) -> ExtractedClaimData:
    """Aggregate unique pages into structured ExtractedClaimData."""
    active_pages = [p for p in pages if not p.is_duplicate]
    # Normalize any raw Devanagari terms without mutating original page text.
    normalized_texts = [normalize_hindi_terms(p.raw_text) for p in active_pages if p.raw_text]
    combined = "\n".join(normalized_texts)

    data = ExtractedClaimData(
        claim_id=claim_id,
        pages=pages,
        duplicate_page_ids=[p.page_id for p in pages if p.is_duplicate],
        document_types_found=sorted({p.doc_type for p in active_pages if p.doc_type != "unknown"}),
    )

    patterns = {
        "patient_name": r"(?:patient(?:\s*name)?|insured\s*name|member\s*name|मरीज\s*का\s*नाम)(?:\s*\([^)]*\))?\s*[:\-]\s*([A-Za-z][A-Za-z .]{1,50})",
        "hospital_name": r"(?:hospital(?:\s*name)?)(?:\s*\([^)]*\))?\s*[:\-]\s*([A-Za-z0-9][A-Za-z0-9 .&,-]{1,60})",
        "policy_number": r"(?:policy(?:\s*(?:no|number))?)(?:\s*\([^)]*\))?\s*[:\-]\s*(STH\d{6,10})",
        "admission_date": r"(?:admission\s*date|date\s*of\s*admission|admitted|doa|भर्ती\s*तिथि)(?:\s*\([^)]*\))?\s*[:\-]\s*([0-9/\-]{8,10})",
        "discharge_date": r"(?:discharge\s*date|date\s*of\s*discharge|discharged|dod|छुट्टी\s*तिथि)(?:\s*\([^)]*\))?\s*[:\-]\s*([0-9/\-]{8,10})",
        "diagnosis": r"(?:diagnosis|primary\s*diagnosis|निदान)(?:\s*\([^)]*\))?\s*[:\-]\s*([^\n]{2,60})",
    }
    for field_name, pattern in patterns.items():
        found = False
        for page in active_pages:
            if not page.raw_text:
                continue
            page_txt = normalize_hindi_terms(page.raw_text)
            for m in re.finditer(pattern, page_txt, re.IGNORECASE):
                val = m.group(1).strip().splitlines()[0].strip()
                if _is_placeholder(val):
                    continue
                if field_name in {"admission_date", "discharge_date"}:
                    val = _parse_date(val) or val
                setattr(data, field_name, val)
                data.field_sources[field_name] = page.source_file
                found = True
                break
            if found:
                break

    if re.search(r"\b(accident|road traffic|rta|trauma|fracture from fall)\b", combined, re.IGNORECASE):
        data.is_accident = True

    if re.search(r"\bicu\b", combined, re.IGNORECASE):
        data.room_type = "icu"

    total_pat = r"(?:total\s*billed|bill\s*total|grand\s*total|final\s*total|net\s*total|(?<!sub)\btotal)\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*([\d,]+(?:\.\d{1,2})?)"
    for page in active_pages:
        if not page.raw_text:
            continue
        tm = re.search(total_pat, page.raw_text, re.IGNORECASE)
        if tm:
            data.stated_total_billed = _parse_amount(tm.group(1))
            data.field_sources["total_billed"] = page.source_file
            break

    rent_match = re.search(
        r"(?:room\s*rent|icu\s*rent)\s*(?:per\s*day|/day)?\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*([\d,]+(?:\.\d{1,2})?)\s*(?:(?:/|\s*per\s*)\s*day)?",
        combined,
        re.IGNORECASE,
    )
    rent_per_day_line = re.search(
        r"(?:room\s*rent|icu\s*rent)\s*(?:per\s*day|/\s*day)\s*[:\-]\s*(?:INR|Rs\.?|₹)?\s*([\d,]+(?:\.\d{1,2})?)",
        combined,
        re.IGNORECASE,
    )
    if rent_per_day_line:
        data.room_rent_per_day = _parse_amount(rent_per_day_line.group(1))
    elif rent_match and re.search(r"(?:/|\s*per\s*)\s*day", rent_match.group(0), re.IGNORECASE):
        data.room_rent_per_day = _parse_amount(rent_match.group(1))

    days_match = re.search(r"(?:days|length\s*of\s*stay|stay)\s*[:\-]?\s*(\d{1,3})", combined, re.IGNORECASE)
    if days_match:
        data.days = int(days_match.group(1))
    elif data.admission_date and data.discharge_date:
        try:
            d1 = datetime.strptime(data.admission_date, "%Y-%m-%d")
            d2 = datetime.strptime(data.discharge_date, "%Y-%m-%d")
            diff = (d2 - d1).days
            if diff > 0:
                data.days = diff
        except ValueError:
            pass

    # Parse itemized lines of the form: "Item Description : 12,500" or "Item - INR 1,200"
    skip_labels = (
        "total billed",
        "bill total",
        "grand total",
        "final total",
        "net total",
        "subtotal",
        "sum insured",
        "bill no",
        "bill date",
        "policy no",
        "per day",
        "/day",
    )
    skip_exact = {"total", "days", "age", "sum insured", "length of stay", "stay", "amount", "particulars", "quantity", "qty", "rate"}
    for raw_line in combined.splitlines():
        line = raw_line.strip()
        if not line or any(lbl in line.lower() for lbl in skip_labels):
            continue
        m = re.match(
            r"^([A-Za-z][A-Za-z0-9\s/()&.,\-]{2,55}?)\s*[:\-]\s*(?:INR|Rs\.?|₹)?\s*([\d,]+(?:\.\d{1,2})?)$",
            line,
        )
        if not m:
            continue
        desc = m.group(1).strip()
        if desc.lower() in skip_exact:
            continue
        amount = _parse_amount(m.group(2))
        if amount <= 0:
            continue
        data.line_items.append(
            BillLineItem(
                description=desc,
                category=categorize_line_item(desc),
                amount=amount,
            )
        )

    data.computed_line_items_total = round(sum(item.amount for item in data.line_items), 2)

    populated = sum(
        1
        for v in (
            data.patient_name,
            data.policy_number,
            data.admission_date,
            data.discharge_date,
            data.diagnosis,
            data.stated_total_billed or data.computed_line_items_total or None,
        )
        if v
    )
    data.extraction_confidence = round(populated / 6.0, 2)
    return data
