"""Vercel Python Serverless Function entrypoint for Starr Health Claims Copilot.

Defines a literal top-level `class handler(BaseHTTPRequestHandler)` so Vercel's
static Python entrypoint detector finds it cleanly, while reusing 100% of our
existing WorkbenchApp & HTTP handler logic from `src/api/server.py`.
"""

from __future__ import annotations

import os
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Always force writable /tmp on Vercel serverless (repo directory is read-only)
# and use repo-root committed metadata files (`data/` is excluded by .vercelignore).
os.environ["AUDIT_LOG_PATH"] = "/tmp/audit_log.jsonl"
os.environ["OCR_CACHE_DIR"] = "/tmp/ocr_cache"
os.environ["SOAP_CACHE_PATH"] = "/tmp/soap_cache.json"
os.environ["CLAIMS_INDEX_PATH"] = str(ROOT / "claims_index.json")
os.environ["GOLD_SET_PATH"] = str(ROOT / "gold_set_20.json")
os.environ["POLICIES_DIR"] = str(ROOT / "policies")
os.environ["CLAIMS_DIR"] = "/tmp/claims"
os.environ["SYNC_EVAL_HOOK"] = "true"
os.environ.setdefault("DATA_RESIDENCY_REGION", "ap-south-1")

from src.api.server import WorkbenchApp, make_workbench_handler  # noqa: E402

_app = WorkbenchApp(eval_uploads_dir=Path("/tmp/eval_uploads"))
_InnerHandler = make_workbench_handler(_app)


from urllib.parse import parse_qs, urlencode, urlparse

class handler(BaseHTTPRequestHandler):
    """Top-level Vercel HTTP handler delegating to WorkbenchHandler."""

    def _restore_original_path(self) -> None:
        """Restore original request path when Vercel rewrites to /api/index.py?__path=/..."""
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/index"):
            qs = parse_qs(parsed.query, keep_blank_values=True)
            orig = qs.pop("__path", None)
            if orig and orig[0]:
                new_path = orig[0]
                if not new_path.startswith("/"):
                    new_path = "/" + new_path
                # Collapse accidental double leading slashes.
                while new_path.startswith("//"):
                    new_path = new_path[1:]
                remaining_q = urlencode(qs, doseq=True)
                self.path = f"{new_path}?{remaining_q}" if remaining_q else new_path
                return
            for hdr in ("x-vercel-original-url", "x-forwarded-uri", "x-invoke-path"):
                val = self.headers.get(hdr)
                if val:
                    self.path = val
                    return

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return _InnerHandler.log_message(self, format, *args)

    def _send_json(self, status: int, data: object, headers: dict[str, str] | None = None) -> None:
        return _InnerHandler._send_json(self, status, data, headers)

    def _send_html(self, status: int, html: str) -> None:
        return _InnerHandler._send_html(self, status, html)

    def _read_json(self) -> dict[str, object]:
        return _InnerHandler._read_json(self)

    def _current_user(self) -> str | None:
        return _InnerHandler._current_user(self)

    def _require_auth(self) -> str | None:
        return _InnerHandler._require_auth(self)

    def server_claims_dir(self) -> Path:
        return _InnerHandler.server_claims_dir(self)

    def do_GET(self) -> None:  # noqa: N802
        self._restore_original_path()
        return _InnerHandler.do_GET(self)

    def do_POST(self) -> None:  # noqa: N802
        self._restore_original_path()
        return _InnerHandler.do_POST(self)
