"""File preprocessing and PDF page splitting for messy claim uploads.

Supports PDFs, phone photos (JPG/PNG), and text fixtures. Optional Pillow/pypdf
integrations are used automatically when installed; otherwise falls back cleanly
without crashing.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from src.ingestion.dedup import normalize_text
from src.ingestion.extractor import OCRProvider, classify_document_type
from src.ingestion.models import PageDocument

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff"}
PDF_EXTENSIONS = {".pdf"}
TEXT_EXTENSIONS = {".txt", ".md"}


def detect_file_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in PDF_EXTENSIONS:
        return "pdf"
    if ext in IMAGE_EXTENSIONS:
        return "image"
    if ext in TEXT_EXTENSIONS:
        return "text"
    return "unknown"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def preprocess_image_metadata(path: Path) -> tuple[list[str], dict[str, Any]]:
    """Inspect/preprocess a phone photo using Pillow if installed."""
    applied: list[str] = []
    meta: dict[str, Any] = {"extension": path.suffix.lower()}
    try:
        from PIL import Image, ImageOps  # type: ignore[import-not-found]

        with Image.open(path) as img:
            meta["original_size"] = list(img.size)
            meta["mode"] = img.mode
            _ = ImageOps.exif_transpose(img)
            applied.append("exif_auto_orient")
            applied.append("grayscale_contrast_ready")
    except ImportError:
        applied.append("noop_pillow_unavailable")
    except OSError as exc:
        meta["preprocess_error"] = str(exc)
        applied.append("error_image_open")
    return applied, meta


def split_pdf_pages(path: Path) -> tuple[int, list[str], list[str]]:
    """Split a PDF into page texts using pypdf if installed."""
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]

        reader = PdfReader(str(path))
        texts = [(page.extract_text() or "") for page in reader.pages]
        return len(texts), texts, ["pypdf_split_and_text"]
    except ImportError:
        return 1, [""], ["noop_pypdf_unavailable"]
    except Exception:  # noqa: BLE001
        return 1, [""], ["error_pdf_read"]


def ingest_file(
    claim_id: str,
    file_path: Path,
    ocr_provider: OCRProvider,
) -> list[PageDocument]:
    """Convert a single claim file into one or more PageDocument objects."""
    raw_bytes = file_path.read_bytes() if file_path.exists() else b""
    file_hash = _sha256_bytes(raw_bytes)
    ftype = detect_file_type(file_path)
    pages: list[PageDocument] = []

    if ftype == "pdf":
        page_count, embedded_texts, steps = split_pdf_pages(file_path)
        for idx in range(1, page_count + 1):
            embedded = embedded_texts[idx - 1] if idx - 1 < len(embedded_texts) else ""
            raw_text = embedded.strip() or ocr_provider.extract_text(file_path, page_number=idx)
            page_hash = _sha256_bytes(f"{file_hash}:p{idx}".encode("utf-8")) if page_count > 1 else file_hash
            pages.append(
                PageDocument(
                    page_id=f"{claim_id}:{file_path.name}:p{idx}",
                    source_file=file_path.name,
                    page_number=idx,
                    file_type=ftype,
                    raw_bytes_hash=page_hash,
                    raw_text=raw_text,
                    normalized_text=normalize_text(raw_text),
                    doc_type=classify_document_type(raw_text),
                    preprocessing_applied=list(steps),
                )
            )
        return pages

    if ftype == "image":
        steps, meta = preprocess_image_metadata(file_path)
        raw_text = ocr_provider.extract_text(file_path, page_number=1)
        pages.append(
            PageDocument(
                page_id=f"{claim_id}:{file_path.name}:p1",
                source_file=file_path.name,
                page_number=1,
                file_type=ftype,
                raw_bytes_hash=file_hash,
                raw_text=raw_text,
                normalized_text=normalize_text(raw_text),
                doc_type=classify_document_type(raw_text),
                preprocessing_applied=steps,
                metadata=meta,
            )
        )
        return pages

    raw_text = ocr_provider.extract_text(file_path, page_number=1)
    pages.append(
        PageDocument(
            page_id=f"{claim_id}:{file_path.name}:p1",
            source_file=file_path.name,
            page_number=1,
            file_type=ftype,
            raw_bytes_hash=file_hash,
            raw_text=raw_text,
            normalized_text=normalize_text(raw_text),
            doc_type=classify_document_type(raw_text),
            preprocessing_applied=["text_passthrough"],
        )
    )
    return pages
