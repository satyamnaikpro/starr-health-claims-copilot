"""Page-level deduplication for messy multi-page health claims.

Applies three escalating checks:
1. Exact raw byte SHA-256 hash match (`exact_bytes`).
2. Normalized OCR text SHA-256 hash match (`normalized_text`).
3. Token Jaccard similarity >= threshold (`near_duplicate_text`).
"""

from __future__ import annotations

import hashlib
import re

from src.ingestion.models import PageDocument


def normalize_text(text: str) -> str:
    """Lowercase, strip punctuation noise, and collapse whitespace for fingerprinting."""
    cleaned = re.sub(r"[^a-z0-9\s]", " ", (text or "").lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def _text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _token_set(norm_text: str) -> set[str]:
    return {tok for tok in norm_text.split() if len(tok) >= 2}


def jaccard_similarity(tokens_a: set[str], tokens_b: set[str]) -> float:
    if not tokens_a or not tokens_b:
        return 0.0
    union = tokens_a | tokens_b
    if not union:
        return 0.0
    return len(tokens_a & tokens_b) / len(union)


def deduplicate_pages(
    pages: list[PageDocument],
    similarity_threshold: float = 0.90,
    min_tokens_for_fuzzy: int = 5,
) -> tuple[list[PageDocument], list[PageDocument]]:
    """Mark duplicate pages in-place and return (unique_pages, duplicate_pages)."""
    seen_byte_hashes: dict[str, str] = {}
    seen_text_hashes: dict[str, str] = {}
    seen_token_sets: list[tuple[str, set[str]]] = []

    unique: list[PageDocument] = []
    duplicates: list[PageDocument] = []

    for page in pages:
        if not page.normalized_text and page.raw_text:
            page.normalized_text = normalize_text(page.raw_text)

        if page.raw_bytes_hash and page.raw_bytes_hash in seen_byte_hashes:
            page.is_duplicate = True
            page.duplicate_of = seen_byte_hashes[page.raw_bytes_hash]
            page.duplicate_reason = "exact_bytes"
            duplicates.append(page)
            continue

        text_hash = _text_digest(page.normalized_text) if page.normalized_text else ""
        if text_hash and text_hash in seen_text_hashes:
            page.is_duplicate = True
            page.duplicate_of = seen_text_hashes[text_hash]
            page.duplicate_reason = "normalized_text"
            duplicates.append(page)
            continue

        tokens = _token_set(page.normalized_text)
        matched_id: str | None = None
        if len(tokens) >= min_tokens_for_fuzzy:
            for prev_id, prev_tokens in seen_token_sets:
                if jaccard_similarity(tokens, prev_tokens) >= similarity_threshold:
                    matched_id = prev_id
                    break

        if matched_id is not None:
            page.is_duplicate = True
            page.duplicate_of = matched_id
            page.duplicate_reason = "near_duplicate_text"
            duplicates.append(page)
            continue

        page.is_duplicate = False
        page.duplicate_of = None
        page.duplicate_reason = None
        if page.raw_bytes_hash:
            seen_byte_hashes[page.raw_bytes_hash] = page.page_id
        if text_hash:
            seen_text_hashes[text_hash] = page.page_id
        if len(tokens) >= min_tokens_for_fuzzy:
            seen_token_sets.append((page.page_id, tokens))
        unique.append(page)

    return unique, duplicates
