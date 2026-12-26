"""Resumable Google Drive claims sync helper using the `gdrive` CLI.

Usage:
    python -m src.adapters.data_sync --folder-id <CLAIMS_FOLDER_ID> --claims CLM001,CLM002
    python -m src.adapters.data_sync --folder-id <CLAIMS_FOLDER_ID> --all
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path
from typing import Any

from src.config import REPO_ROOT

DEFAULT_CLAIMS_FOLDER_ID = "1V7LEgWyP2eDJC4IlkEZmUpGTYh_d5FVt"


def _run_gdrive_json(args: list[str], max_retries: int = 4) -> Any:
    cmd = ["gdrive", *args, "--json"]
    for attempt in range(max_retries + 1):
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            return json.loads(proc.stdout)
        stderr = proc.stderr or proc.stdout
        if "RATE_LIMIT_EXCEEDED" in stderr or "403" in stderr or "429" in stderr:
            if attempt < max_retries:
                time.sleep(2.0 * (2**attempt))
                continue
        raise RuntimeError(f"gdrive command failed: {' '.join(cmd)}\n{stderr}")
    raise RuntimeError("Exhausted retries for gdrive command")


def _download_file(file_id: str, out_path: Path, max_retries: int = 4) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["gdrive", "readonly", "download", file_id, "--out", str(out_path)]
    for attempt in range(max_retries + 1):
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            return
        stderr = proc.stderr or proc.stdout
        if "RATE_LIMIT_EXCEEDED" in stderr or "403" in stderr or "429" in stderr:
            if attempt < max_retries:
                time.sleep(2.0 * (2**attempt))
                continue
        raise RuntimeError(f"Failed to download {file_id} -> {out_path}\n{stderr}")


def sync_claims(
    folder_id: str = DEFAULT_CLAIMS_FOLDER_ID,
    target_claims: set[str] | None = None,
    dest_root: Path | None = None,
) -> dict[str, int]:
    """Download selected (or all) CLMxxx folders with resume & rate-limit backoff."""
    root = dest_root or (REPO_ROOT / "claims")
    folders = _run_gdrive_json(["readonly", "ls", folder_id, "--max", "200"])
    downloaded = 0
    skipped = 0

    for entry in folders:
        name = entry.get("name", "")
        if target_claims is not None and name not in target_claims:
            continue
        claim_dir = root / name
        claim_dir.mkdir(parents=True, exist_ok=True)
        files = _run_gdrive_json(["readonly", "ls", entry["id"], "--max", "100"])
        for f in files:
            out_path = claim_dir / f["name"]
            if out_path.exists() and out_path.stat().st_size > 0:
                skipped += 1
                continue
            _download_file(f["id"], out_path)
            downloaded += 1
    return {"downloaded": downloaded, "skipped": skipped}


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync claims/CLMxxx folders from Google Drive")
    parser.add_argument("--folder-id", default=DEFAULT_CLAIMS_FOLDER_ID)
    parser.add_argument("--claims", default="", help="Comma-separated claim IDs (e.g. CLM001,CLM002)")
    parser.add_argument("--all", action="store_true", help="Download all 60 claims")
    args = parser.parse_args()

    targets = None if args.all else {c.strip() for c in args.claims.split(",") if c.strip()}
    if targets is None or targets:
        stats = sync_claims(folder_id=args.folder_id, target_claims=targets)
        print(f"Sync complete: downloaded={stats['downloaded']}, skipped={stats['skipped']}")
    else:
        parser.error("Specify --claims CLM001,... or --all")


if __name__ == "__main__":
    main()
