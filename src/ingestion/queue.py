"""Async bounded job queue for multi-file claim document ingestion."""

from __future__ import annotations

import os
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from src.ingestion.dedup import deduplicate_pages
from src.ingestion.extractor import LocalTextOCRProvider, OCRProvider, extract_claim_entities
from src.ingestion.models import ExtractedClaimData, IngestionJob, PageDocument
from src.ingestion.preprocessor import ingest_file


class IngestionQueue:
    """Thread-pool backed async ingestion queue for claims (10–40 pages/claim)."""

    def __init__(
        self,
        max_workers: int | None = None,
        ocr_provider: OCRProvider | None = None,
        dedup_threshold: float = 0.90,
    ) -> None:
        workers = max_workers or int(os.getenv("MAX_CONCURRENT_CLAIMS", "4"))
        self._executor = ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="ingest")
        self._ocr_provider = ocr_provider or LocalTextOCRProvider()
        self._dedup_threshold = dedup_threshold
        self._lock = threading.Lock()
        self._jobs: dict[str, IngestionJob] = {}
        self._futures: dict[str, Future[ExtractedClaimData]] = {}

    def submit_claim(self, claim_id: str, file_paths: list[Path]) -> IngestionJob:
        job_id = f"job-{uuid.uuid4().hex[:10]}"
        job = IngestionJob(
            job_id=job_id,
            claim_id=claim_id,
            status="queued",
            total_files=len(file_paths),
        )
        with self._lock:
            self._jobs[job_id] = job
            future = self._executor.submit(self._process_claim, job_id, claim_id, file_paths)
            self._futures[job_id] = future
        return job

    def _process_claim(
        self,
        job_id: str,
        claim_id: str,
        file_paths: list[Path],
    ) -> ExtractedClaimData:
        with self._lock:
            job = self._jobs[job_id]
            job.status = "processing"
            job.started_at = time.time()

        try:
            all_pages: list[PageDocument] = []
            for fp in file_paths:
                pages = ingest_file(claim_id, fp, self._ocr_provider)
                all_pages.extend(pages)
                with self._lock:
                    job.processed_files += 1

            deduplicate_pages(all_pages, similarity_threshold=self._dedup_threshold)
            extracted = extract_claim_entities(claim_id, all_pages)

            with self._lock:
                job.status = "completed"
                job.result = extracted
                job.completed_at = time.time()
            return extracted
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                job.status = "failed"
                job.error = str(exc)
                job.completed_at = time.time()
            raise

    def get_job(self, job_id: str) -> IngestionJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def wait(self, job_id: str, timeout: float | None = 30.0) -> ExtractedClaimData:
        with self._lock:
            future = self._futures[job_id]
        return future.result(timeout=timeout)

    def wait_all(self, timeout: float | None = 60.0) -> list[IngestionJob]:
        with self._lock:
            items = list(self._futures.items())
        for _, fut in items:
            fut.result(timeout=timeout)
        with self._lock:
            return list(self._jobs.values())

    def shutdown(self, wait: bool = True) -> None:
        self._executor.shutdown(wait=wait)
