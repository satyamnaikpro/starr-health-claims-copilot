"""Batch adjudication runner for all 60 claims (CLM001-CLM060).

Usage:
    python -m src.batch_run --out data/adjudications_60.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from src.adapters.claims_loader import load_claims_index
from src.adapters.soap import SOAPClient
from src.config import REPO_ROOT, AppConfig
from src.ingestion import GeminiVisionOCRProvider, IngestionQueue, LocalTextOCRProvider
from src.pipeline import ClaimsCopilotPipeline
from src.reasoning import ImmutableAuditLog


def run_batch(
    output_path: Path | None = None,
    claims_dir: Path | None = None,
    max_claims: int | None = None,
    ocr_mode: str = "auto",
) -> dict[str, Any]:
    cfg = AppConfig.from_env()
    root_claims = claims_dir or cfg.claims_dir
    out_file = output_path or (REPO_ROOT / "data" / "adjudications_summary.json")

    entries = load_claims_index(cfg.claims_index_path)
    if max_claims is not None:
        entries = entries[:max_claims]

    if ocr_mode == "gemini":
        ocr_provider = GeminiVisionOCRProvider(cache_dir=cfg.ocr_cache_dir)
    elif ocr_mode == "local":
        ocr_provider = LocalTextOCRProvider()
    else:
        gem = GeminiVisionOCRProvider(cache_dir=cfg.ocr_cache_dir)
        ocr_provider = gem if (gem.api_key and "PASTE_" not in gem.api_key) else LocalTextOCRProvider()

    queue = IngestionQueue(ocr_provider=ocr_provider)
    soap = SOAPClient(cfg.soap)
    audit = ImmutableAuditLog(cfg.audit_log_path)
    pipeline = ClaimsCopilotPipeline(soap_client=soap, audit_log=audit)

    results: list[dict[str, Any]] = []
    skipped: list[str] = []

    try:
        for entry in entries:
            file_paths = [p for p in entry.resolved_paths(root_claims) if p.exists()]
            if not file_paths:
                skipped.append(entry.claim_id)
                continue
            job = queue.submit_claim(entry.claim_id, file_paths)
            extracted = queue.wait(job.job_id)
            if not extracted.policy_number:
                extracted.policy_number = entry.policy_number
            res = pipeline.adjudicate(extracted)
            results.append(res.to_dict())
    finally:
        queue.shutdown()

    ok, err = audit.verify_integrity()
    summary = {
        "total_indexed": len(entries),
        "processed": len(results),
        "skipped_missing_files": len(skipped),
        "skipped_claim_ids": skipped,
        "audit_integrity_ok": ok,
        "audit_integrity_error": err,
        "results": results,
    }
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Starr Health Claims Copilot batch adjudication")
    parser.add_argument("--out", default="data/adjudications_summary.json", help="Output JSON path")
    parser.add_argument("--limit", type=int, default=None, help="Optional limit on number of claims")
    parser.add_argument("--ocr", choices=["auto", "gemini", "local"], default="auto", help="OCR provider mode")
    args = parser.parse_args()

    summary = run_batch(output_path=Path(args.out), max_claims=args.limit, ocr_mode=args.ocr)
    print(
        f"Batch complete: processed={summary['processed']}/{summary['total_indexed']}, "
        f"skipped={summary['skipped_missing_files']}, "
        f"audit_integrity_ok={summary['audit_integrity_ok']}"
    )


if __name__ == "__main__":
    main()
