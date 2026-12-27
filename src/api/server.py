"""Zero-dependency HTTP API & Officer Workbench server (incognito-ready).

Exact Official Test Hook Contract (gated by `ENABLE_EVAL_HOOK=true`):
- `POST /api/eval/claims`
    Accepts `{"claim_id", "policy_number", "files": ["<url>", ...], "network": true|false}`.
    Downloads files, queues the claim asynchronously, and returns `{"status_url": "..."}`.
- `GET /api/eval/claims/{claim_id}`
    Returns `{"status": "queued|processing|ready|failed", "result": {"decision", "payable_amount",
    "claim_type": "inpatient|daycare", "fields": {"patient_name", "admission_date",
    "discharge_date", "diagnosis", "total_billed"}, "fraud_flags": [...]}}`.

Also exposes Officer Workbench UI (`/`), signed HttpOnly session auth,
claims queue, officer overrides, network status re-adjudication, and audit chain check.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import threading
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from src.adapters.claims_loader import load_claims_index
from src.adapters.soap import MemberProfile, SOAPClient
from src.config import REPO_ROOT, AppConfig, SOAPConfig, load_dotenv
from src.ingestion import GeminiVisionOCRProvider, IngestionQueue, LocalTextOCRProvider
from src.ingestion.models import BillLineItem, ExtractedClaimData, PageDocument
from src.pipeline import ClaimsCopilotPipeline
from src.reasoning.audit_log import ImmutableAuditLog
from src.storage import PostgresStore

SESSION_COOKIE = "starr_session"
SESSION_TTL_SECONDS = 8 * 3600
UI_HTML_PATH = REPO_ROOT / "src" / "ui" / "index.html"
_FILE_CONTENT_TYPES: dict[str, str] = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".txt": "text/plain; charset=utf-8",
}


def _sign_session(username: str, secret: str) -> str:
    payload = json.dumps({"u": username, "exp": int(time.time()) + SESSION_TTL_SECONDS}, separators=(",", ":"))
    b64 = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")
    sig = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def _verify_session(token: str | None, secret: str) -> str | None:
    if not token or "." not in token:
        return None
    b64, sig = token.split(".", 1)
    expected = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    padded = b64 + "=" * (-len(b64) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if int(data.get("exp", 0)) < int(time.time()):
        return None
    return str(data.get("u", "")) or None


def _parse_network(val: Any) -> bool | None:
    if val is True or (isinstance(val, str) and val.strip().lower() == "true"):
        return True
    if val is False or (isinstance(val, str) and val.strip().lower() == "false"):
        return False
    return None


def _download_eval_files(claim_id: str, file_refs: list[str], dest_root: Path) -> list[Path]:
    claim_dir = dest_root / claim_id
    claim_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for idx, ref in enumerate(file_refs, start=1):
        ref_str = str(ref).strip()
        if not ref_str:
            continue
        if ref_str.startswith(("http://", "https://")):
            fname = Path(urlparse(ref_str).path).name or f"file_{idx}.bin"
            out_path = claim_dir / fname
            req = urllib.request.Request(ref_str, headers={"User-Agent": "StarrClaimsCopilot/1.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                out_path.write_bytes(resp.read())
            paths.append(out_path)
        else:
            local_path = Path(ref_str)
            if local_path.exists():
                paths.append(local_path)
    return paths


def _claim_from_eval_payload(body: dict[str, Any]) -> tuple[ExtractedClaimData, MemberProfile | None]:
    claim_id = str(body.get("claim_id") or f"EVAL-{uuid.uuid4().hex[:8].upper()}")
    raw_items = body.get("line_items") or []
    line_items = [
        BillLineItem(
            description=str(it.get("description", "Item")),
            category=str(it.get("category", "other")),
            amount=float(it.get("amount", 0.0)),
        )
        for it in raw_items
    ]
    computed_total = round(sum(i.amount for i in line_items), 2)
    stated_total = body.get("stated_total_billed", body.get("total_billed"))
    stated_total_f = float(stated_total) if stated_total is not None else (computed_total if line_items else None)

    pages: list[PageDocument] = []
    ds_text = str(body.get("discharge_summary", "") or "")
    if ds_text:
        pages.append(
            PageDocument(
                page_id=f"{claim_id}:ds:p1",
                source_file="discharge_summary",
                page_number=1,
                file_type="text",
                raw_bytes_hash=hashlib.sha256(ds_text.encode("utf-8")).hexdigest(),
                raw_text=ds_text,
                doc_type="discharge_summary",
            )
        )

    claim = ExtractedClaimData(
        claim_id=claim_id,
        patient_name=body.get("patient_name"),
        hospital_name=body.get("hospital_name"),
        policy_number=body.get("policy_number"),
        admission_date=body.get("admission_date"),
        discharge_date=body.get("discharge_date"),
        diagnosis=body.get("diagnosis"),
        is_accident=bool(body.get("is_accident", False)),
        room_type=str(body.get("room_type", "normal")),
        room_rent_per_day=float(body["room_rent_per_day"]) if body.get("room_rent_per_day") is not None else None,
        days=int(body["days"]) if body.get("days") is not None else None,
        claim_type=body.get("claim_type"),
        network=_parse_network(body.get("network")),
        line_items=line_items,
        stated_total_billed=stated_total_f,
        computed_line_items_total=computed_total,
        pages=pages,
    )

    member: MemberProfile | None = None
    raw_member = body.get("member")
    if isinstance(raw_member, dict) and raw_member.get("plan_name"):
        member = MemberProfile(
            policy_number=str(raw_member.get("policy_number") or claim.policy_number or ""),
            plan_name=str(raw_member["plan_name"]),
            age=int(raw_member.get("age", 40)),
            sum_insured=float(raw_member.get("sum_insured", 500000.0)),
            first_policy_start_date=str(raw_member.get("first_policy_start_date", "2020-01-01")),
            fetched_at=time.time(),
            source="eval_payload",
        )
    return claim, member


_ALLOWED_UPLOAD_EXTS = {".pdf", ".jpg", ".jpeg", ".png", ".webp", ".txt"}
_MAX_UPLOAD_FILES = 12
_MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB total decoded


def _safe_filename(name: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name or fallback).name).strip("._")
    if not cleaned:
        cleaned = fallback
    ext = Path(cleaned).suffix.lower()
    if ext not in _ALLOWED_UPLOAD_EXTS:
        cleaned = f"{Path(cleaned).stem or 'file'}.txt"
    return cleaned


def _save_uploaded_files(claim_id: str, file_items: list[dict[str, Any]], dest_root: Path) -> list[Path]:
    """Decode base64-uploaded files safely under dest_root/<claim_id>/."""
    if len(file_items) > _MAX_UPLOAD_FILES:
        raise ValueError(f"Maximum {_MAX_UPLOAD_FILES} files allowed per claim upload")
    safe_claim = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(claim_id).name).strip("_") or "CLM_NEW"
    claim_dir = dest_root / safe_claim
    claim_dir.mkdir(parents=True, exist_ok=True)
    saved: list[Path] = []
    total_bytes = 0
    used_names: set[str] = set()
    for idx, item in enumerate(file_items, start=1):
        raw_name = str(item.get("filename") or item.get("name") or f"upload_{idx}.pdf")
        fname = _safe_filename(raw_name, f"upload_{idx}.pdf")
        if fname in used_names:
            p = Path(fname)
            fname = f"{p.stem}_{idx}{p.suffix}"
        used_names.add(fname)
        b64 = str(item.get("content_base64") or item.get("data") or "").strip()
        if "," in b64 and b64.startswith("data:"):
            b64 = b64.split(",", 1)[1]
        if not b64:
            continue
        raw = base64.b64decode(b64, validate=False)
        total_bytes += len(raw)
        if total_bytes > _MAX_UPLOAD_BYTES:
            raise ValueError("Total upload size exceeds 10 MB limit")
        target = claim_dir / fname
        target.write_bytes(raw)
        saved.append(target)
    if not saved:
        raise ValueError("No valid files provided for upload")
    return saved


def _format_eval_hook_result(claim: ExtractedClaimData, res_dict: dict[str, Any]) -> dict[str, Any]:
    """Build the EXACT official test hook `result` schema."""
    return {
        "decision": res_dict["decision"],
        "payable_amount": res_dict["payable_amount"],
        "claim_type": res_dict.get("claim_type", "inpatient"),
        "fields": {
            "patient_name": claim.patient_name,
            "admission_date": claim.admission_date,
            "discharge_date": claim.discharge_date,
            "diagnosis": claim.diagnosis,
            "total_billed": res_dict.get("total_billed", 0.0),
        },
        "fraud_flags": list(res_dict.get("fraud_flags", [])),
    }


class WorkbenchApp:
    """In-process state container for the Officer Workbench API and async eval hook."""

    def __init__(
        self,
        audit_log_path: Path | None = None,
        admin_user: str | None = None,
        admin_password: str | None = None,
        session_secret: str | None = None,
        soap_client: SOAPClient | None = None,
        enable_eval_hook: bool | None = None,
        eval_uploads_dir: Path | None = None,
        sync_eval_hook: bool | None = None,
    ) -> None:
        load_dotenv()
        self.audit_log = ImmutableAuditLog(
            audit_log_path or Path(os.getenv("AUDIT_LOG_PATH", str(REPO_ROOT / "data" / "audit_log.jsonl")))
        )
        self.admin_user = admin_user if admin_user is not None else os.getenv("WORKBENCH_ADMIN_USER", "officer@starrhealth.local")
        self.admin_password = admin_password if admin_password is not None else os.getenv("WORKBENCH_ADMIN_PASSWORD", "")
        self.session_secret = session_secret or os.getenv("SESSION_SECRET") or secrets.token_hex(32)
        if enable_eval_hook is None:
            self.enable_eval_hook = os.getenv("ENABLE_EVAL_HOOK", "false").strip().lower() in {"1", "true", "yes"}
        else:
            self.enable_eval_hook = enable_eval_hook
        if sync_eval_hook is None:
            self.sync_eval_hook = os.getenv("SYNC_EVAL_HOOK", "false").strip().lower() in {"1", "true", "yes"}
        else:
            self.sync_eval_hook = sync_eval_hook
        app_cfg = AppConfig.from_env()
        self.claims_dir = app_cfg.claims_dir
        self.claims_file_base_url = os.getenv("CLAIMS_FILE_BASE_URL", "").strip().rstrip("/")
        self.eval_uploads_dir = eval_uploads_dir or (REPO_ROOT / "data" / "eval_uploads")
        self.eval_jobs_dir = self.audit_log.path.parent / "eval_jobs"
        self._deletions_path = self.audit_log.path.parent / "deleted_items.json"
        self.pg_store = PostgresStore()
        self.claims_index = load_claims_index(app_cfg.claims_index_path)
        self.seed_decisions: dict[str, dict[str, Any]] = {}
        seed_path = REPO_ROOT / "seed_decisions.json"
        if seed_path.exists():
            try:
                loaded = json.loads(seed_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.seed_decisions = loaded
            except (OSError, ValueError):
                self.seed_decisions = {}
        self.soap_client = soap_client or SOAPClient(SOAPConfig.from_env())
        self.pipeline = ClaimsCopilotPipeline(soap_client=self.soap_client, audit_log=self.audit_log)
        gem = GeminiVisionOCRProvider(cache_dir=app_cfg.ocr_cache_dir)
        ocr_provider = gem if (gem.api_key and "PASTE_" not in gem.api_key) else LocalTextOCRProvider()
        self._ingestion_queue = IngestionQueue(ocr_provider=ocr_provider)
        self._eval_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="eval-hook")
        self._eval_lock = threading.Lock()
        self._eval_jobs: dict[str, dict[str, Any]] = {}
        self._eval_claims: dict[str, tuple[ExtractedClaimData, MemberProfile | None, dict[str, Any]]] = {}

    def _persist_eval_job(self, claim_id: str, job: dict[str, Any]) -> None:
        self.pg_store.save_eval_job(claim_id, job)
        try:
            self.eval_jobs_dir.mkdir(parents=True, exist_ok=True)
            (self.eval_jobs_dir / f"{Path(claim_id).name}.json").write_text(
                json.dumps(job), encoding="utf-8"
            )
        except OSError:
            return

    def _load_eval_job(self, claim_id: str) -> dict[str, Any] | None:
        pg_job = self.pg_store.load_eval_job(claim_id)
        if pg_job is not None:
            return pg_job
        path = self.eval_jobs_dir / f"{Path(claim_id).name}.json"
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def shutdown(self) -> None:
        self._eval_executor.shutdown(wait=False)
        self._ingestion_queue.shutdown(wait=False)

    def enqueue_eval_claim(self, body: dict[str, Any], actor: str = "eval:api") -> str:
        """Queue an eval claim and return its status_url.

        On persistent servers, executes asynchronously on ThreadPoolExecutor.
        On serverless runtimes (where CPU freezes after response), `sync_eval_hook=True`
        completes the job before returning `status_url` so subsequent GET returns `ready`.
        """
        claim_id = str(body.get("claim_id") or f"EVAL-{uuid.uuid4().hex[:8].upper()}")
        body = {**body, "claim_id": claim_id}
        queued_job = {
            "claim_id": claim_id,
            "status": "queued",
            "result": None,
            "error": None,
        }
        with self._eval_lock:
            self._eval_jobs[claim_id] = queued_job
        self._persist_eval_job(claim_id, queued_job)

        if self.sync_eval_hook:
            self._run_eval_job(claim_id, body, actor)
        else:
            self._eval_executor.submit(self._run_eval_job, claim_id, body, actor)
        return f"/api/eval/claims/{claim_id}"

    def _run_eval_job(self, claim_id: str, body: dict[str, Any], actor: str) -> None:
        with self._eval_lock:
            self._eval_jobs[claim_id]["status"] = "processing"
        try:
            file_refs = body.get("files") or []
            if file_refs:
                downloaded = _download_eval_files(claim_id, file_refs, self.eval_uploads_dir)
                if downloaded:
                    job = self._ingestion_queue.submit_claim(claim_id, downloaded)
                    extracted = self._ingestion_queue.wait(job.job_id)
                    if not extracted.policy_number:
                        extracted.policy_number = body.get("policy_number")
                    if extracted.network is None:
                        extracted.network = _parse_network(body.get("network"))
                    if body.get("claim_type") and not extracted.claim_type:
                        extracted.claim_type = body.get("claim_type")
                    # Preserve optional explicit member payload if supplied alongside files.
                    _, member = _claim_from_eval_payload(body)
                    claim = extracted
                else:
                    claim, member = _claim_from_eval_payload(body)
            else:
                claim, member = _claim_from_eval_payload(body)

            result = self.pipeline.adjudicate(claim, member=member, actor=actor)
            res_dict = result.to_dict()
            hook_result = _format_eval_hook_result(claim, res_dict)

            with self._eval_lock:
                self._eval_claims[claim_id] = (claim, member, res_dict)
                ready_job = {
                    "claim_id": claim_id,
                    "status": "ready",
                    "result": hook_result,
                    "error": None,
                }
                self._eval_jobs[claim_id] = ready_job
            self._persist_eval_job(claim_id, ready_job)
        except Exception as exc:  # noqa: BLE001
            with self._eval_lock:
                failed_job = {
                    "claim_id": claim_id,
                    "status": "failed",
                    "result": None,
                    "error": str(exc),
                }
                self._eval_jobs[claim_id] = failed_job
            self._persist_eval_job(claim_id, failed_job)

    def enqueue_uploaded_claim(
        self,
        claim_id: str,
        policy_number: str,
        network: bool | None,
        saved_paths: list[Path],
        actor: str,
    ) -> str:
        """Queue an officer-uploaded claim through IngestionQueue -> Rules -> Fraud -> Audit."""
        queued_job: dict[str, Any] = {
            "claim_id": claim_id,
            "policy_number": policy_number,
            "network": network,
            "status": "queued",
            "result": None,
            "claim_summary": None,
            "error": None,
            "source": "upload",
        }
        with self._eval_lock:
            self._eval_jobs[claim_id] = queued_job
        self._persist_eval_job(claim_id, queued_job)

        if self.sync_eval_hook:
            self._run_uploaded_job(claim_id, policy_number, network, saved_paths, actor)
        else:
            self._eval_executor.submit(
                self._run_uploaded_job, claim_id, policy_number, network, saved_paths, actor
            )
        return f"/api/claims/upload/{claim_id}"

    def _run_uploaded_job(
        self,
        claim_id: str,
        policy_number: str,
        network: bool | None,
        saved_paths: list[Path],
        actor: str,
    ) -> None:
        with self._eval_lock:
            if claim_id in self._eval_jobs:
                self._eval_jobs[claim_id]["status"] = "processing"
        try:
            job = self._ingestion_queue.submit_claim(claim_id, saved_paths)
            extracted = self._ingestion_queue.wait(job.job_id)
            extracted.policy_number = policy_number or extracted.policy_number
            if network is not None:
                extracted.network = network
            result = self.pipeline.adjudicate(extracted, actor=actor)
            res_dict = result.to_dict()
            hook_result = _format_eval_hook_result(extracted, res_dict)
            file_names = [p.name for p in saved_paths]
            claim_summary = {
                "claim_id": claim_id,
                "policy_number": extracted.policy_number or policy_number,
                "file_count": len(file_names),
                "files": file_names,
                "downloaded": len(file_names),
                "files_available": True,
                "storage_mode": "upload",
                "decision": res_dict["decision"],
                "payable_amount": res_dict["payable_amount"],
                "policy_clauses": res_dict["policy_clauses"],
                "reason": res_dict["reason"],
                "rules_version": res_dict.get("rules_version", "v1"),
                "claim_type": res_dict.get("claim_type", "inpatient"),
                "network": res_dict.get("network"),
                "fraud_flags": res_dict.get("fraud_flags", []),
                "fields": {
                    "patient_name": extracted.patient_name,
                    "hospital_name": extracted.hospital_name,
                    "admission_date": extracted.admission_date,
                    "discharge_date": extracted.discharge_date,
                    "diagnosis": extracted.diagnosis,
                    "total_billed": res_dict.get("total_billed"),
                },
                "field_sources": extracted.field_sources,
                "calculation_trace": res_dict.get("calculation_trace", []),
                "processing_ms": None,
                "last_audit_id": res_dict.get("audit_id"),
            }
            with self._eval_lock:
                self._eval_claims[claim_id] = (extracted, None, res_dict)
                ready_job: dict[str, Any] = {
                    "claim_id": claim_id,
                    "policy_number": extracted.policy_number or policy_number,
                    "network": network,
                    "status": "ready",
                    "result": hook_result,
                    "claim_summary": claim_summary,
                    "error": None,
                    "source": "upload",
                }
                self._eval_jobs[claim_id] = ready_job
            self._persist_eval_job(claim_id, ready_job)
        except Exception as exc:  # noqa: BLE001
            with self._eval_lock:
                failed_job: dict[str, Any] = {
                    "claim_id": claim_id,
                    "status": "failed",
                    "result": None,
                    "claim_summary": None,
                    "error": str(exc),
                    "source": "upload",
                }
                self._eval_jobs[claim_id] = failed_job
            self._persist_eval_job(claim_id, failed_job)

    def get_eval_status(self, claim_id: str) -> dict[str, Any] | None:
        with self._eval_lock:
            job = self._eval_jobs.get(claim_id)
        if job is None:
            job = self._load_eval_job(claim_id)
            if job is None:
                return None
        out: dict[str, Any] = {"status": job["status"], "result": job["result"]}
        if job.get("error"):
            out["error"] = job["error"]
        return out

    def list_eval_claims(self) -> list[dict[str, Any]]:
        with self._eval_lock:
            return [
                {"claim_id": cid, "status": job["status"], "result": job["result"]}
                for cid, job in self._eval_jobs.items()
            ]

    def update_claim_network(self, claim_id: str, network: bool, actor: str) -> dict[str, Any]:
        with self._eval_lock:
            existing = self._eval_claims.get(claim_id)
        if existing is not None:
            claim, member, prev_res = existing
            claim.network = network
            pinned_version = prev_res.get("rules_version")
            new_res = self.pipeline.adjudicate(
                claim, member=member, actor=actor, rules_version=pinned_version
            )
            new_dict = new_res.to_dict()
            with self._eval_lock:
                self._eval_claims[claim_id] = (claim, member, new_dict)
                self._eval_jobs[claim_id] = {
                    "claim_id": claim_id,
                    "status": "ready",
                    "result": _format_eval_hook_result(claim, new_dict),
                    "error": None,
                }
            return new_dict

        event = self.audit_log.record(
            claim_id=claim_id,
            actor=actor,
            action="network_status_updated",
            payload={"network": network},
        )
        return {"claim_id": claim_id, "network": network, "audit_id": event.audit_id}

    def _load_deletions(self) -> dict[str, Any]:
        if not self._deletions_path.exists():
            return {"claims": [], "files": {}}
        try:
            data = json.loads(self._deletions_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {"claims": list(data.get("claims", [])), "files": dict(data.get("files", {}))}
        except (OSError, ValueError):
            pass
        return {"claims": [], "files": {}}

    def _save_deletions(self, data: dict[str, Any]) -> None:
        try:
            self._deletions_path.parent.mkdir(parents=True, exist_ok=True)
            self._deletions_path.write_text(json.dumps(data), encoding="utf-8")
        except OSError:
            pass

    def delete_claim(self, claim_id: str, actor: str) -> dict[str, Any]:
        safe_claim = Path(claim_id).name
        with self._eval_lock:
            self._eval_claims.pop(claim_id, None)
            self._eval_jobs.pop(claim_id, None)
        job_file = self.eval_jobs_dir / f"{safe_claim}.json"
        if job_file.exists():
            try:
                job_file.unlink()
            except OSError:
                pass
        up_dir = self.eval_uploads_dir / safe_claim
        if up_dir.exists() and up_dir.is_dir():
            shutil.rmtree(up_dir, ignore_errors=True)
        dels = self._load_deletions()
        if claim_id not in dels["claims"]:
            dels["claims"].append(claim_id)
        dels["files"].pop(claim_id, None)
        self._save_deletions(dels)
        ev = self.audit_log.record(claim_id=claim_id, actor=actor, action="claim_deleted", payload={})
        return {"deleted": True, "claim_id": claim_id, "audit_id": ev.audit_id}

    def delete_claim_file(self, claim_id: str, filename: str, actor: str) -> dict[str, Any]:
        safe_claim = Path(claim_id).name
        safe_file = Path(filename).name
        up_file = self.eval_uploads_dir / safe_claim / safe_file
        if up_file.exists() and up_file.is_file():
            try:
                up_file.unlink()
            except OSError:
                pass
        job_file = self.eval_jobs_dir / f"{safe_claim}.json"
        if job_file.exists():
            try:
                job = json.loads(job_file.read_text(encoding="utf-8"))
                summary = job.get("claim_summary")
                if isinstance(summary, dict) and isinstance(summary.get("files"), list):
                    summary["files"] = [f for f in summary["files"] if f != safe_file]
                    summary["file_count"] = len(summary["files"])
                    summary["downloaded"] = len(summary["files"])
                    job_file.write_text(json.dumps(job), encoding="utf-8")
            except (OSError, ValueError):
                pass
        dels = self._load_deletions()
        fmap = dels.setdefault("files", {})
        cur = list(fmap.get(claim_id, []))
        if safe_file not in cur:
            cur.append(safe_file)
        fmap[claim_id] = cur
        self._save_deletions(dels)
        ev = self.audit_log.record(claim_id=claim_id, actor=actor, action="file_deleted", payload={"filename": safe_file})
        return {"deleted": True, "claim_id": claim_id, "filename": safe_file, "audit_id": ev.audit_id}

    def build_claims_list(self) -> list[dict[str, Any]]:
        deletions = self._load_deletions()
        deleted_claims = set(deletions.get("claims", []))
        deleted_files_map: dict[str, set[str]] = {
            k: set(v) for k, v in (deletions.get("files") or {}).items()
        }
        events = self.audit_log.read_events()
        latest_by_claim: dict[str, dict[str, Any]] = {}
        network_by_claim: dict[str, bool | None] = {}
        for ev in events:
            cid = ev["claim_id"]
            latest_by_claim[cid] = ev
            p = ev.get("payload", {})
            if "network" in p:
                network_by_claim[cid] = p["network"]

        items: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        for entry in self.claims_index:
            if entry.claim_id in deleted_claims:
                continue
            seen_ids.add(entry.claim_id)
            ev = latest_by_claim.get(entry.claim_id)
            seed = self.seed_decisions.get(entry.claim_id, {})
            decision = seed.get("decision", "pending")
            payable_amount = seed.get("payable_amount")
            policy_clauses = list(seed.get("policy_clauses", []))
            reason = seed.get("reason", "Awaiting adjudication run")
            rules_version = seed.get("rules_version", "v1")
            claim_type = seed.get("claim_type", "inpatient")
            network: bool | None = network_by_claim.get(entry.claim_id, seed.get("network"))
            fraud_flags: list[str] = list(seed.get("fraud_flags", []))
            fields: dict[str, Any] = dict(seed.get("fields", {}))
            field_sources: dict[str, str] = dict(seed.get("field_sources", {}))
            calc_trace: list[dict[str, Any]] = list(seed.get("calculation_trace", []))
            processing_ms = seed.get("processing_ms")
            if ev:
                p = ev.get("payload", {})
                rules_version = p.get("rules_version", rules_version)
                claim_type = p.get("claim_type", claim_type)
                if "fraud_flags" in p:
                    fraud_flags = list(p["fraud_flags"])
                if ev.get("action") == "officer_override":
                    after = p.get("after", {})
                    decision = after.get("decision", "query")
                    payable_amount = after.get("payable_amount")
                    reason = f"Officer override: {p.get('note', '')}".strip()
                    policy_clauses = p.get("policy_clauses", policy_clauses)
                elif ev.get("action") == "adjudication_completed":
                    decision = p.get("decision", decision)
                    payable_amount = p.get("payable_amount", payable_amount)
                    reason = p.get("reason", reason)
                    policy_clauses = p.get("policy_clauses", policy_clauses)

            if entry.claim_id in self._eval_claims:
                calc_trace = self._eval_claims[entry.claim_id][2].get("calculation_trace", calc_trace)

            avail = entry.local_availability(self.claims_dir)
            del_files = deleted_files_map.get(entry.claim_id, set())
            visible_files = [f for f in entry.files if f not in del_files]
            if avail["downloaded"] > 0:
                storage_mode = "local"
                files_available = True
            elif self.claims_file_base_url:
                storage_mode = "remote"
                files_available = True
            else:
                storage_mode = "serverless_metadata_only"
                files_available = False
            items.append(
                {
                    "claim_id": entry.claim_id,
                    "policy_number": entry.policy_number,
                    "file_count": len(visible_files),
                    "files": visible_files,
                    "downloaded": avail["downloaded"],
                    "files_available": files_available,
                    "storage_mode": storage_mode,
                    "decision": decision,
                    "payable_amount": payable_amount,
                    "policy_clauses": policy_clauses,
                    "reason": reason,
                    "rules_version": rules_version,
                    "claim_type": claim_type,
                    "network": network,
                    "fraud_flags": fraud_flags,
                    "fields": fields,
                    "field_sources": field_sources,
                    "calculation_trace": calc_trace,
                    "processing_ms": processing_ms,
                    "last_audit_id": ev.get("audit_id") if ev else None,
                }
            )

        with self._eval_lock:
            eval_snapshot = list(self._eval_claims.items())
        for cid, (claim, _, res) in eval_snapshot:
            if cid in seen_ids or cid in deleted_claims:
                continue
            seen_ids.add(cid)
            del_files = deleted_files_map.get(cid, set())
            vis_files = [p.source_file for p in claim.pages if p.source_file not in del_files]
            items.append(
                {
                    "claim_id": cid,
                    "policy_number": claim.policy_number or "-",
                    "file_count": len(vis_files),
                    "files": vis_files,
                    "downloaded": len(vis_files),
                    "decision": res["decision"],
                    "payable_amount": res["payable_amount"],
                    "policy_clauses": res["policy_clauses"],
                    "reason": res["reason"],
                    "rules_version": res.get("rules_version", "v1"),
                    "claim_type": res.get("claim_type", "inpatient"),
                    "network": res.get("network"),
                    "fraud_flags": res.get("fraud_flags", []),
                    "fields": {
                        "patient_name": claim.patient_name,
                        "hospital_name": claim.hospital_name,
                        "admission_date": claim.admission_date,
                        "discharge_date": claim.discharge_date,
                        "diagnosis": claim.diagnosis,
                        "total_billed": res.get("total_billed"),
                    },
                    "field_sources": claim.field_sources,
                    "files_available": len(claim.pages) > 0 or bool(self.claims_file_base_url),
                    "storage_mode": "local" if claim.pages else "serverless_metadata_only",
                    "calculation_trace": res.get("calculation_trace", []),
                    "processing_ms": None,
                    "last_audit_id": res.get("audit_id"),
                }
            )

        # Include persisted officer-uploaded claims across serverless cold starts.
        if self.eval_jobs_dir.exists():
            for jf in sorted(self.eval_jobs_dir.glob("*.json")):
                try:
                    data = json.loads(jf.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                summary = data.get("claim_summary")
                if not isinstance(summary, dict):
                    continue
                cid = summary.get("claim_id")
                if not cid or cid in seen_ids or cid in deleted_claims:
                    continue
                seen_ids.add(cid)
                items.append(summary)
        return items

    def answer_claim_question(self, claim_id: str, question: str) -> dict[str, Any]:
        """Bonus: Single-claim grounded Q&A strictly from extracted facts & rule trace."""
        claims = {c["claim_id"]: c for c in self.build_claims_list()}
        c = claims.get(claim_id)
        if not c:
            raise KeyError(claim_id)

        q = (question or "").strip().lower()
        fields = c.get("fields", {})
        sources = c.get("field_sources", {})
        trace = c.get("calculation_trace", [])
        clauses = c.get("policy_clauses", [])
        flags = c.get("fraud_flags", [])

        # Grounded deterministic answers (zero LLM math).
        parts: list[str] = []
        citations: list[str] = []

        if any(k in q for k in ("fraud", "flag", "suspicious", "tamper", "mismatch", "duplicate")):
            if flags:
                parts.append(f"Flagged under Clause 7.4: {', '.join(flags)}.")
                citations.append("Cl. 7.4")
            else:
                parts.append("No fraud or inconsistency flags were triggered on this claim.")
        elif any(k in q for k in ("clause", "rule", "cite", "policy", "why")):
            if clauses:
                parts.append(f"Applicable clauses: {', '.join('Cl. ' + cl for cl in clauses)}.")
                citations.extend([f"Cl. {cl}" for cl in clauses])
            parts.append(f"Decision is {str(c['decision']).upper()} (payable INR {c['payable_amount'] if c['payable_amount'] is not None else 'pending'}). Reason: {c.get('reason', '-')}")
            if trace:
                steps_txt = "; ".join(f"Cl. {st['clause']} {st['label']}: -INR {st['deduction']:,.0f}" for st in trace)
                parts.append(f"Deduction breakdown: {steps_txt}.")
        elif any(k in q for k in ("source", "page", "where", "file", "document", "proof")):
            if sources:
                parts.append("Extracted field sources: " + "; ".join(f"{k} -> {v}" for k, v in sources.items()) + ".")
                citations.extend(sorted(set(sources.values())))
            else:
                parts.append(f"Claim documents: {', '.join(c.get('files', []))}.")
        elif any(k in q for k in ("diagnosis", "illness", "disease", "condition")):
            src = sources.get("diagnosis", "claim docs")
            parts.append(f"Diagnosis: {fields.get('diagnosis') or 'Not extracted'} (source: {src}).")
            citations.append(src)
        elif any(k in q for k in ("date", "admit", "discharge", "stay")):
            parts.append(
                f"Admission: {fields.get('admission_date') or 'N/A'} (source: {sources.get('admission_date', 'N/A')}); "
                f"Discharge: {fields.get('discharge_date') or 'N/A'} (source: {sources.get('discharge_date', 'N/A')})."
            )
        elif any(k in q for k in ("pay", "amount", "deduct", "total", "math", "bill", "copay", "co-pay", "room")):
            if trace:
                steps_txt = "; ".join(
                    f"Cl. {st['clause']} {st['label']}: INR {st['before_amount']:,.0f} - INR {st['deduction']:,.0f} = INR {st['after_amount']:,.0f}"
                    for st in trace
                )
                parts.append(f"Deterministic calculation (rules {c.get('rules_version', 'v1')}, {c.get('claim_type', 'inpatient')}): {steps_txt}. Final payable: INR {c['payable_amount']}.")
                citations.extend([f"Cl. {st['clause']}" for st in trace])
            else:
                parts.append(f"Total billed: {fields.get('total_billed', 'N/A')}, payable: {c['payable_amount'] if c['payable_amount'] is not None else 'pending'}.")
        elif any(k in q for k in ("patient", "name", "hospital", "network")):
            parts.append(
                f"Patient: {fields.get('patient_name') or 'N/A'} (source: {sources.get('patient_name', 'N/A')}); "
                f"Hospital: {fields.get('hospital_name') or 'N/A'}; Network: {c.get('network')}."
            )
        else:
            parts.append(
                f"{claim_id} ({c['policy_number']}, rules {c.get('rules_version', 'v1')}, {c.get('claim_type', 'inpatient')}): "
                f"decision={str(c['decision']).upper()}, payable=INR {c['payable_amount']}, "
                f"diagnosis={fields.get('diagnosis') or 'N/A'}, clauses={clauses or 'none'}, fraud_flags={flags or 'none'}. "
                f"Reason: {c.get('reason', '-')}"
            )
            citations.extend([f"Cl. {cl}" for cl in clauses])

        return {
            "claim_id": claim_id,
            "question": question,
            "answer": " ".join(parts),
            "citations": list(dict.fromkeys(citations)),
            "grounded_on": "deterministic_snapshot",
        }

    def answer_copilot_question(self, question: str, claim_id: str | None = None) -> dict[str, Any]:
        """Dedicated AI Copilot endpoint: LLM-synthesized answer grounded strictly on deterministic facts."""
        claims = self.build_claims_list()
        claims_by_id = {c["claim_id"]: c for c in claims}
        target_cid = (claim_id or "").strip() or None
        if target_cid and target_cid not in claims_by_id:
            raise KeyError(target_cid)

        # Build compact deterministic context (zero math in LLM).
        if target_cid:
            c = claims_by_id[target_cid]
            det = self.answer_claim_question(target_cid, question)
            citations = list(det.get("citations", []))
            facts = {
                "scope": "single_claim",
                "claim_id": c["claim_id"],
                "policy_number": c["policy_number"],
                "decision": c["decision"],
                "payable_amount": c["payable_amount"],
                "rules_version": c.get("rules_version", "v1"),
                "claim_type": c.get("claim_type", "inpatient"),
                "network": c.get("network"),
                "policy_clauses": c.get("policy_clauses", []),
                "fraud_flags": c.get("fraud_flags", []),
                "reason": c.get("reason"),
                "fields": c.get("fields", {}),
                "field_sources": c.get("field_sources", {}),
                "calculation_trace": c.get("calculation_trace", []),
            }
            fallback_ans = det["answer"]
        else:
            metrics = self.build_metrics()
            flagged = [
                {"claim_id": c["claim_id"], "flags": c.get("fraud_flags", []), "payable": c.get("payable_amount")}
                for c in claims
                if c.get("fraud_flags")
            ]
            total_payable = sum(float(c["payable_amount"]) for c in claims if c.get("payable_amount") is not None)
            daycare_count = sum(1 for c in claims if c.get("claim_type") == "daycare")
            v2_count = sum(1 for c in claims if c.get("rules_version") == "v2")
            top_claims = [
                {
                    "claim_id": c["claim_id"],
                    "policy": c["policy_number"],
                    "decision": c["decision"],
                    "payable": c.get("payable_amount"),
                    "clauses": c.get("policy_clauses", []),
                    "flags": c.get("fraud_flags", []),
                    "diagnosis": (c.get("fields") or {}).get("diagnosis"),
                }
                for c in claims
            ]
            facts = {
                "scope": "portfolio",
                "total_claims": len(claims),
                "counts": metrics["counts"],
                "total_payable_inr": round(total_payable, 2),
                "avg_tat_seconds": metrics["avg_tat_seconds"],
                "daycare_claims": daycare_count,
                "v2_claims": v2_count,
                "flagged_claims": flagged,
                "claims_summary": top_claims[:65],
            }
            citations = ["Cl. 3.1–7.4"] if flagged else []
            fallback_ans = (
                f"Across {len(claims)} claims: Approve {metrics['counts'].get('approve', 0)}, "
                f"Partial {metrics['counts'].get('partial', 0)}, Query {metrics['counts'].get('query', 0)}, "
                f"Reject {metrics['counts'].get('reject', 0)}. Total payable: INR {total_payable:,.0f}. "
                f"Flagged under Cl. 7.4: {', '.join(f['claim_id'] for f in flagged) or 'None'}."
            )

        api_key = (os.getenv("LLM_API_KEY", "") or os.getenv("OCR_API_KEY", "")).strip()
        if api_key and "PASTE_" not in api_key:
            primary_model = os.getenv("LLM_MODEL", "gemini-3.1-flash-lite").strip() or "gemini-3.1-flash-lite"
            prompt = (
                "You are Starr Health's Claims Officer AI Assistant. Answer the officer's question "
                "clearly and concisely using ONLY the deterministic JSON facts below. "
                "NEVER invent numbers or perform financial calculations yourself; quote the exact INR amounts, "
                "decisions, source filenames, and policy clause numbers provided.\n\n"
                f"FACTS:\n{json.dumps(facts, ensure_ascii=False)}\n\n"
                f"QUESTION: {question}"
            )
            for model_name in list(dict.fromkeys([primary_model, "gemini-3.1-flash-lite", "gemini-3-flash-preview"])):
                try:
                    req = urllib.request.Request(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}",
                        data=json.dumps({
                            "contents": [{"parts": [{"text": prompt}]}],
                            "generationConfig": {"temperature": 0.1, "maxOutputTokens": 450},
                        }).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=18) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                    text_out = (
                        data.get("candidates", [{}])[0]
                        .get("content", {})
                        .get("parts", [{}])[0]
                        .get("text", "")
                        .strip()
                    )
                    if text_out:
                        return {
                            "claim_id": target_cid or "ALL",
                            "question": question,
                            "answer": text_out,
                            "citations": citations,
                            "model": model_name,
                            "grounded_on": "llm_over_deterministic_facts",
                        }
                except Exception:  # noqa: BLE001
                    continue

        return {
            "claim_id": target_cid or "ALL",
            "question": question,
            "answer": fallback_ans,
            "citations": citations,
            "model": "deterministic-fallback",
            "grounded_on": "deterministic_snapshot",
        }

    def build_metrics(self) -> dict[str, Any]:
        claims = self.build_claims_list()
        counts = {"approve": 0, "partial": 0, "reject": 0, "query": 0, "pending": 0}
        tat_ms_values: list[float] = []
        for c in claims:
            dec = c["decision"]
            counts[dec] = counts.get(dec, 0) + 1
            if c.get("processing_ms") is not None:
                tat_ms_values.append(float(c["processing_ms"]))
        avg_tat_s = round((sum(tat_ms_values) / len(tat_ms_values)) / 1000.0, 2) if tat_ms_values else None
        ok, err = self.audit_log.verify_integrity()
        return {
            "total_claims": len(claims),
            "adjudicated_count": len(claims) - counts.get("pending", 0),
            "avg_tat_seconds": avg_tat_s,
            "counts": counts,
            "audit_integrity_ok": ok,
            "audit_integrity_error": err,
        }


def make_workbench_handler(app: WorkbenchApp) -> type[BaseHTTPRequestHandler]:
    class WorkbenchHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            if os.getenv("WORKBENCH_VERBOSE") == "1":
                super().log_message(format, *args)

        def _send_json(self, status: int, data: Any, headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            if headers:
                for k, v in headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, status: int, html: str) -> None:
            raw = html.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            try:
                return json.loads(self.rfile.read(length).decode("utf-8"))
            except ValueError:
                return {}

        def _current_user(self) -> str | None:
            raw_cookie = self.headers.get("Cookie", "")
            if not raw_cookie:
                return None
            cookie = SimpleCookie()
            cookie.load(raw_cookie)
            morsel = cookie.get(SESSION_COOKIE)
            return _verify_session(morsel.value if morsel else None, app.session_secret)

        def _require_auth(self) -> str | None:
            user = self._current_user()
            if not user:
                self._send_json(401, {"error": "Authentication required"})
                return None
            return user

        def server_claims_dir(self) -> Path:
            return app.claims_dir

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path

            if path == "/" or path == "/index.html":
                if UI_HTML_PATH.exists():
                    self._send_html(200, UI_HTML_PATH.read_text(encoding="utf-8"))
                else:
                    self._send_html(200, "<h1>Starr Health Claims Copilot</h1>")
                return

            if path == "/api/health":
                ok, err = app.audit_log.verify_integrity()
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "audit_integrity_ok": ok,
                        "audit_error": err,
                        "storage_backend": "postgres" if app.pg_store.enabled else "file",
                    },
                )
                return

            # Official Test Hook: GET /api/eval/claims and GET /api/eval/claims/{claim_id}
            if path == "/api/eval/claims" or path.startswith("/api/eval/claims/"):
                if not app.enable_eval_hook:
                    self._send_json(404, {"error": "Eval hook disabled (set ENABLE_EVAL_HOOK=true)"})
                    return
                if path == "/api/eval/claims":
                    self._send_json(200, {"claims": app.list_eval_claims()})
                    return
                cid = path[len("/api/eval/claims/") :].strip("/")
                status_payload = app.get_eval_status(cid)
                if not status_payload:
                    self._send_json(404, {"error": f"Eval claim {cid} not found"})
                    return
                self._send_json(200, status_payload)
                return

            if path == "/api/me":
                user = self._require_auth()
                if user:
                    self._send_json(200, {"user": user})
                return

            if path == "/api/metrics":
                if not self._require_auth():
                    return
                self._send_json(200, app.build_metrics())
                return

            if path == "/api/claims":
                if not self._require_auth():
                    return
                self._send_json(200, {"claims": app.build_claims_list()})
                return

            if path.startswith("/api/claims/upload/"):
                if not self._require_auth():
                    return
                cid = path[len("/api/claims/upload/") :].strip("/")
                status = app.get_eval_status(cid)
                if status is None:
                    self._send_json(404, {"error": f"Upload job {cid} not found"})
                    return
                self._send_json(200, status)
                return

            if path.startswith("/api/claims/"):
                if not self._require_auth():
                    return
                rest = path[len("/api/claims/") :].strip("/")
                if "/files/" in rest:
                    claim_id, fname = rest.split("/files/", 1)
                    safe_claim = Path(claim_id).name
                    safe_file = Path(fname).name
                    target = (self.server_claims_dir() / safe_claim / safe_file).resolve()
                    base_dir = self.server_claims_dir().resolve()
                    if base_dir not in target.parents or not target.exists() or not target.is_file():
                        upload_base = app.eval_uploads_dir.resolve()
                        upload_target = (app.eval_uploads_dir / safe_claim / safe_file).resolve()
                        if upload_base in upload_target.parents and upload_target.exists() and upload_target.is_file():
                            target = upload_target
                        elif app.claims_file_base_url:
                            remote_url = f"{app.claims_file_base_url}/{safe_claim}/{safe_file}"
                            self.send_response(302)
                            self.send_header("Location", remote_url)
                            self.end_headers()
                            return
                        else:
                            self._send_json(404, {"error": "File not mounted on this deployment"})
                            return
                    data = target.read_bytes()
                    ctype = _FILE_CONTENT_TYPES.get(target.suffix.lower(), "application/octet-stream")
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "private, max-age=300")
                    self.end_headers()
                    self.wfile.write(data)
                    return

                claim_id = rest
                claims = {c["claim_id"]: c for c in app.build_claims_list()}
                claim = claims.get(claim_id)
                if not claim:
                    self._send_json(404, {"error": f"Claim {claim_id} not found"})
                    return
                claim["audit_events"] = app.audit_log.read_events(claim_id)
                self._send_json(200, claim)
                return

            if path == "/api/audit":
                if not self._require_auth():
                    return
                ok, err = app.audit_log.verify_integrity()
                self._send_json(
                    200,
                    {"integrity_ok": ok, "integrity_error": err, "events": app.audit_log.read_events()},
                )
                return

            self._send_json(404, {"error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path

            # Official Test Hook: POST /api/eval/claims -> {"status_url": "..."}
            if path == "/api/eval/claims":
                if not app.enable_eval_hook:
                    self._send_json(404, {"error": "Eval hook disabled (set ENABLE_EVAL_HOOK=true)"})
                    return
                body = self._read_json()
                status_url = app.enqueue_eval_claim(body)
                self._send_json(202, {"status_url": status_url})
                return

            if path == "/api/login":
                body = self._read_json()
                user = str(body.get("username", "")).strip()
                pwd = str(body.get("password", ""))
                if not app.admin_password:
                    self._send_json(503, {"error": "WORKBENCH_ADMIN_PASSWORD is not configured on server"})
                    return
                if hmac.compare_digest(user, app.admin_user) and hmac.compare_digest(pwd, app.admin_password):
                    tok = _sign_session(user, app.session_secret)
                    self._send_json(
                        200,
                        {"user": user},
                        headers={
                            "Set-Cookie": f"{SESSION_COOKIE}={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL_SECONDS}"
                        },
                    )
                else:
                    self._send_json(401, {"error": "Invalid credentials"})
                return

            if path == "/api/logout":
                self._send_json(
                    200,
                    {"ok": True},
                    headers={"Set-Cookie": f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"},
                )
                return

            if path == "/api/claims/upload":
                actor = self._require_auth()
                if not actor:
                    return
                body = self._read_json()
                raw_cid = str(body.get("claim_id") or "").strip()
                claim_id = (
                    re.sub(r"[^A-Za-z0-9_-]+", "_", raw_cid).strip("_")
                    if raw_cid
                    else f"CLM_NEW_{uuid.uuid4().hex[:6].upper()}"
                )
                policy_number = str(body.get("policy_number") or "").strip()
                if not policy_number:
                    self._send_json(400, {"error": "policy_number is required"})
                    return
                network = _parse_network(body.get("network"))
                files_payload = body.get("files") or []
                if not isinstance(files_payload, list) or not files_payload:
                    self._send_json(400, {"error": "At least one file is required in files[]"})
                    return
                try:
                    saved_paths = _save_uploaded_files(claim_id, files_payload, app.eval_uploads_dir)
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                # If editing an existing uploaded claim, clear any previous deletion marker & include remaining files.
                dels = app._load_deletions()
                if claim_id in dels["claims"]:
                    dels["claims"] = [x for x in dels["claims"] if x != claim_id]
                    app._save_deletions(dels)
                claim_dir = app.eval_uploads_dir / Path(claim_id).name
                all_paths = sorted(p for p in claim_dir.iterdir() if p.is_file()) if claim_dir.exists() else saved_paths
                status_url = app.enqueue_uploaded_claim(
                    claim_id=claim_id,
                    policy_number=policy_number,
                    network=network,
                    saved_paths=all_paths,
                    actor=actor,
                )
                self._send_json(
                    202,
                    {"claim_id": claim_id, "status_url": status_url, "file_count": len(all_paths)},
                )
                return

            if path.startswith("/api/claims/") and path.endswith("/files/delete"):
                actor = self._require_auth()
                if not actor:
                    return
                claim_id = path[len("/api/claims/") : -len("/files/delete")].strip("/")
                body = self._read_json()
                fname = str(body.get("filename") or "").strip()
                if not fname:
                    self._send_json(400, {"error": "filename is required"})
                    return
                res = app.delete_claim_file(claim_id, fname, actor=actor)
                self._send_json(200, res)
                return

            if path.startswith("/api/claims/") and path.endswith("/delete"):
                actor = self._require_auth()
                if not actor:
                    return
                claim_id = path[len("/api/claims/") : -len("/delete")].strip("/")
                res = app.delete_claim(claim_id, actor=actor)
                self._send_json(200, res)
                return

            if path == "/api/copilot/ask":
                if not self._require_auth():
                    return
                body = self._read_json()
                question = str(body.get("question", "")).strip()
                if not question:
                    self._send_json(400, {"error": "question must be non-empty"})
                    return
                claim_id = str(body.get("claim_id") or "").strip() or None
                try:
                    reply = app.answer_copilot_question(question, claim_id=claim_id)
                except KeyError:
                    self._send_json(404, {"error": f"Claim {claim_id} not found"})
                    return
                self._send_json(200, reply)
                return

            if path.startswith("/api/claims/") and path.endswith("/chat"):
                if not self._require_auth():
                    return
                claim_id = path[len("/api/claims/") : -len("/chat")].strip("/")
                body = self._read_json()
                question = str(body.get("question", "")).strip()
                if not question:
                    self._send_json(400, {"error": "question must be non-empty"})
                    return
                try:
                    reply = app.answer_claim_question(claim_id, question)
                except KeyError:
                    self._send_json(404, {"error": f"Claim {claim_id} not found"})
                    return
                self._send_json(200, reply)
                return

            if path.startswith("/api/claims/") and path.endswith("/network"):
                actor = self._require_auth()
                if not actor:
                    return
                claim_id = path[len("/api/claims/") : -len("/network")].strip("/")
                body = self._read_json()
                parsed = _parse_network(body.get("network"))
                if parsed is None:
                    self._send_json(400, {"error": "network must be boolean true or false"})
                    return
                res = app.update_claim_network(claim_id, parsed, actor=actor)
                self._send_json(200, res)
                return

            if path.startswith("/api/claims/") and path.endswith("/override"):
                actor = self._require_auth()
                if not actor:
                    return
                claim_id = path[len("/api/claims/") : -len("/override")].strip("/")
                body = self._read_json()
                decision = str(body.get("decision", "")).strip().lower()
                if decision not in {"approve", "partial", "reject", "query"}:
                    self._send_json(400, {"error": "decision must be approve, partial, reject, or query"})
                    return
                try:
                    payable = float(body.get("payable_amount", 0))
                except (TypeError, ValueError):
                    self._send_json(400, {"error": "payable_amount must be numeric"})
                    return
                clauses = [c.strip() for c in body.get("policy_clauses", []) if str(c).strip()]
                note = str(body.get("note", "")).strip()

                existing = {c["claim_id"]: c for c in app.build_claims_list()}.get(claim_id)
                if not existing:
                    self._send_json(404, {"error": f"Claim {claim_id} not found"})
                    return

                event = app.audit_log.record(
                    claim_id=claim_id,
                    actor=actor,
                    action="officer_override",
                    payload={
                        "before": {
                            "decision": existing["decision"],
                            "payable_amount": existing["payable_amount"],
                        },
                        "after": {"decision": decision, "payable_amount": payable},
                        "policy_clauses": sorted(set(clauses)),
                        "rules_version": existing.get("rules_version", "v1"),
                        "claim_type": existing.get("claim_type", "inpatient"),
                        "network": existing.get("network"),
                        "note": note,
                    },
                )
                self._send_json(200, {"audit_event": event.to_dict()})
                return

            self._send_json(404, {"error": "Not found"})

    return WorkbenchHandler


def start_workbench_server(
    host: str = "127.0.0.1",
    port: int = 3000,
    app: WorkbenchApp | None = None,
) -> ThreadingHTTPServer:
    instance = app or WorkbenchApp()
    return ThreadingHTTPServer((host, port), make_workbench_handler(instance))


if __name__ == "__main__":
    port = int(os.getenv("PORT", "3000"))
    server = start_workbench_server(port=port)
    print(f"Starr Health Claims Copilot Workbench running on http://127.0.0.1:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
