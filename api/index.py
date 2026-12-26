"""Vercel Python Serverless Function entrypoint for Starr Health Claims Copilot.

Routes all incoming HTTP requests through the existing zero-dependency
WorkbenchApp & handler (`src/api/server.py`), keeping identical endpoints,
HttpOnly signed cookie auth, and M7 `/api/eval/claims` contract.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Use writable /tmp for ephemeral audit/cache files on Vercel serverless.
os.environ.setdefault("AUDIT_LOG_PATH", "/tmp/audit_log.jsonl")
os.environ.setdefault("OCR_CACHE_DIR", "/tmp/ocr_cache")
os.environ.setdefault("SOAP_CACHE_PATH", "/tmp/soap_cache.json")
os.environ.setdefault("DATA_RESIDENCY_REGION", "ap-south-1")

from src.api.server import WorkbenchApp, make_workbench_handler  # noqa: E402

_app = WorkbenchApp()
handler = make_workbench_handler(_app)
