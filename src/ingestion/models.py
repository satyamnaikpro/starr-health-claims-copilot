"""Typed models for document ingestion, deduplication, and extracted claim data."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class PageDocument:
    """Single page extracted from a claim PDF or phone photo."""

    page_id: str
    source_file: str
    page_number: int
    file_type: str  # "pdf" | "image" | "text"
    raw_bytes_hash: str
    raw_text: str = ""
    normalized_text: str = ""
    doc_type: str = "unknown"  # final_bill | discharge_summary | prescription | lab_report | member_id | unknown
    is_duplicate: bool = False
    duplicate_of: str | None = None
    duplicate_reason: str | None = None
    preprocessing_applied: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BillLineItem:
    """Structured billing line item parsed from a final bill."""

    description: str
    category: str
    amount: float
    quantity: float = 1.0
    unit_rate: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ExtractedClaimData:
    """Structured medical and billing entities extracted from a claim bundle."""

    claim_id: str
    patient_name: str | None = None
    hospital_name: str | None = None
    policy_number: str | None = None
    admission_date: str | None = None
    discharge_date: str | None = None
    diagnosis: str | None = None
    is_accident: bool = False
    room_type: str = "normal"  # "normal" | "icu"
    room_rent_per_day: float | None = None
    days: int | None = None
    claim_type: str | None = None  # "inpatient" | "daycare" (resolved by rules engine if None)
    network: bool | None = None  # True | False | None ("unknown")
    line_items: list[BillLineItem] = field(default_factory=list)
    stated_total_billed: float | None = None
    computed_line_items_total: float = 0.0
    document_types_found: list[str] = field(default_factory=list)
    pages: list[PageDocument] = field(default_factory=list)
    duplicate_page_ids: list[str] = field(default_factory=list)
    field_sources: dict[str, str] = field(default_factory=dict)
    extraction_confidence: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "line_items": [item.to_dict() for item in self.line_items],
            "pages": [page.to_dict() for page in self.pages],
        }


@dataclass
class IngestionJob:
    """Async ingestion job record tracked by IngestionQueue."""

    job_id: str
    claim_id: str
    status: str = "queued"  # queued | processing | completed | failed
    total_files: int = 0
    processed_files: int = 0
    error: str | None = None
    result: ExtractedClaimData | None = None
    started_at: float | None = None
    completed_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "claim_id": self.claim_id,
            "status": self.status,
            "total_files": self.total_files,
            "processed_files": self.processed_files,
            "error": self.error,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "duplicate_page_count": len(self.result.duplicate_page_ids) if self.result else 0,
            "page_count": len(self.result.pages) if self.result else 0,
        }
