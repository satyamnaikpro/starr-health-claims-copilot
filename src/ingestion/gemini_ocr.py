"""Zero-dependency Gemini Vision OCR provider with SHA-256 disk caching.

Extracts faithful, structured text from scanned PDFs and phone photos (JPG/PNG)
strictly without performing any financial arithmetic (per AGENTS.md Section 2.1).
Results are cached by file SHA-256 hash inside `OCR_CACHE_DIR` (`data/ocr_cache/`)
so repeated runs are instant and avoid duplicate API spend.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

from src.config import REPO_ROOT, load_dotenv

_MIME_TYPES: dict[str, str] = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}

_OCR_PROMPT = (
    "Transcribe ALL visible text from this health insurance claim document verbatim (including handwritten English or Hindi/Devanagari text). "
    "Do NOT perform any calculations, totals, or adjudication decisions. "
    "If any text is in Hindi (Devanagari), transcribe the original Hindi AND provide the English equivalent in parentheses for medical terms, "
    "diagnoses, document types, and bill line items (e.g., मोतियाबिंद (Cataract), डे केयर (day care), डेंगू (Dengue fever), दवाइयाँ (Pharmacy)). "
    "Output clean plain text using 'Key: Value' lines for metadata "
    "(Document Type, Patient Name, Hospital Name, Policy Number, Admission Date, Discharge Date, "
    "Diagnosis, Room (copy full Room line verbatim including 'ICU' if present), Room Type (ICU or Normal), Room Rent per day, Days, Total Billed) and one 'Item Description: Amount' line "
    "per itemized bill line. Preserve exact numbers and dates as printed (ISO YYYY-MM-DD if clear). "
    "If the document mentions 'day care', 'day-care', or 'डे केयर', include 'day care' verbatim."
)


class GeminiVisionOCRProvider:
    """Calls Gemini Vision REST API with local SHA-256 disk caching."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        cache_dir: Path | None = None,
        timeout_seconds: float = 45.0,
        max_retries: int = 6,
    ) -> None:
        load_dotenv()
        self.api_key = (
            api_key
            or os.getenv("OCR_API_KEY", "").strip()
            or os.getenv("LLM_API_KEY", "").strip()
        )
        self.model = model or os.getenv("LLM_MODEL", "gemini-3.1-flash-lite").strip()
        self.fallback_models = [
            m
            for m in (
                self.model,
                "gemini-3.1-flash-lite",
                "gemini-3-flash-preview",
                "gemini-3.5-flash",
            )
            if m
        ]
        # Deduplicate while preserving order.
        self.fallback_models = list(dict.fromkeys(self.fallback_models))
        self.cache_dir = cache_dir or Path(
            os.getenv("OCR_CACHE_DIR", str(REPO_ROOT / "data" / "ocr_cache"))
        )
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries

    def _cache_path(self, file_hash: str) -> Path:
        return self.cache_dir / f"{file_hash}.txt"

    def extract_text(self, file_path: Path, page_number: int = 1) -> str:
        raw_bytes = file_path.read_bytes()
        if file_path.suffix.lower() in {".txt", ".md", ".json", ".csv"}:
            return raw_bytes.decode("utf-8", errors="ignore")
        file_hash = hashlib.sha256(raw_bytes).hexdigest()
        cache_file = self._cache_path(file_hash)
        if cache_file.exists():
            return cache_file.read_text(encoding="utf-8")

        if not self.api_key or "PASTE_" in self.api_key:
            raise RuntimeError("OCR_API_KEY / LLM_API_KEY is not configured in .env")

        mime = _MIME_TYPES.get(file_path.suffix.lower(), "application/octet-stream")
        b64_data = base64.b64encode(raw_bytes).decode("ascii")
        payload = json.dumps(
            {
                "contents": [
                    {
                        "parts": [
                            {"text": _OCR_PROMPT},
                            {"inline_data": {"mime_type": mime, "data": b64_data}},
                        ]
                    }
                ],
                "generationConfig": {"temperature": 0.0},
            }
        ).encode("utf-8")

        last_err: Exception | None = None
        for model_name in self.fallback_models:
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model_name}:generateContent?key={self.api_key}"
            )
            for attempt in range(self.max_retries + 1):
                req = urllib.request.Request(
                    url,
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                        body = json.loads(resp.read().decode("utf-8"))
                    candidates = body.get("candidates") or []
                    parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
                    text = "\n".join(str(p.get("text", "")) for p in parts).strip()
                    self.cache_dir.mkdir(parents=True, exist_ok=True)
                    cache_file.write_text(text, encoding="utf-8")
                    return text
                except urllib.error.HTTPError as exc:
                    last_err = exc
                    if exc.code in {404, 429}:
                        # Immediately move to the next fallback model on quota/404.
                        if exc.code == 429 and model_name == self.fallback_models[-1] and attempt < self.max_retries:
                            time.sleep(min(40.0, 8.0 * (attempt + 1)))
                            continue
                        break
                    if exc.code in {500, 502, 503, 504} and attempt < self.max_retries:
                        time.sleep(min(20.0, 3.0 * (2**attempt)))
                        continue
                    break
                except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
                    last_err = exc
                    if attempt < self.max_retries:
                        time.sleep(min(15.0, 2.0 * (2**attempt)))
                        continue
        raise RuntimeError(f"Gemini Vision OCR failed for {file_path.name}: {last_err}")
