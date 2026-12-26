"""One-command uploader for `data/claims/` -> Supabase Storage (`claims` bucket).

Usage (PowerShell):
    $env:SUPABASE_URL = "https://<project-ref>.supabase.co"
    $env:SUPABASE_SERVICE_ROLE_KEY = "<service_role_key>"
    python -m src.adapters.upload_supabase

Zero external dependencies (Python stdlib only). Secrets stay strictly in env vars.
"""

from __future__ import annotations

import mimetypes
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

from src.config import AppConfig

_CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


def upload_all(bucket: str = "claims") -> None:
    base_url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    service_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not base_url or not service_key:
        print("Error: set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY in environment.", file=sys.stderr)
        sys.exit(1)

    cfg = AppConfig.from_env()
    files = sorted(p for p in cfg.claims_dir.rglob("*") if p.is_file())
    if not files:
        print(f"No files found in {cfg.claims_dir}", file=sys.stderr)
        sys.exit(1)

    uploaded = 0
    failed = 0
    for idx, path in enumerate(files, start=1):
        rel = path.relative_to(cfg.claims_dir).as_posix()
        ctype = _CONTENT_TYPES.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        url = f"{base_url}/storage/v1/object/{bucket}/{rel}"
        req = urllib.request.Request(
            url,
            data=path.read_bytes(),
            headers={
                "Authorization": f"Bearer {service_key}",
                "apikey": service_key,
                "Content-Type": ctype,
                "x-upsert": "true",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                if resp.status in (200, 201):
                    uploaded += 1
                    if idx % 25 == 0 or idx == len(files):
                        print(f"Progress: {idx}/{len(files)} uploaded...")
        except urllib.error.HTTPError as exc:
            failed += 1
            print(f"[FAIL] {rel}: HTTP {exc.code} {exc.read().decode('utf-8', 'replace')[:120]}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"[FAIL] {rel}: {exc}")

    print(f"Done: uploaded={uploaded}, failed={failed}")
    print(f"Set on Vercel -> CLAIMS_FILE_BASE_URL={base_url}/storage/v1/object/public/{bucket}")


if __name__ == "__main__":
    upload_all()
