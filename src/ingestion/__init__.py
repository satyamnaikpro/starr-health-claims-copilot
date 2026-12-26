"""Async document ingestion, OCR/Vision extraction, and page deduplication."""

from src.ingestion.dedup import deduplicate_pages, jaccard_similarity, normalize_text
from src.ingestion.extractor import (
    HINDI_TERM_MAP,
    LocalTextOCRProvider,
    OCRProvider,
    categorize_line_item,
    classify_document_type,
    extract_claim_entities,
    normalize_hindi_terms,
)
from src.ingestion.gemini_ocr import GeminiVisionOCRProvider
from src.ingestion.models import BillLineItem, ExtractedClaimData, IngestionJob, PageDocument
from src.ingestion.preprocessor import detect_file_type, ingest_file
from src.ingestion.queue import IngestionQueue

__all__ = [
    "HINDI_TERM_MAP",
    "BillLineItem",
    "ExtractedClaimData",
    "GeminiVisionOCRProvider",
    "IngestionJob",
    "IngestionQueue",
    "LocalTextOCRProvider",
    "OCRProvider",
    "PageDocument",
    "categorize_line_item",
    "classify_document_type",
    "deduplicate_pages",
    "detect_file_type",
    "extract_claim_entities",
    "ingest_file",
    "jaccard_similarity",
    "normalize_hindi_terms",
    "normalize_text",
]
