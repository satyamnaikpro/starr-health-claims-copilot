# ARCHITECTURE.md — Starr Health Claims Copilot

## 1. System Architecture

```mermaid
flowchart LR
    U[Officer Workbench UI] <--> API[API / Tool Layer]
    API --> Q[Async Ingestion Queue]
    Q --> OCR[OCR / Vision + Page Dedup]
    OCR --> EXT[Structured Entity Extractor]
    API --> SOAP[SOAP Core Adapter + Cache]
    EXT --> RULES[Deterministic Policy Rules Engine]
    SOAP --> RULES
    EXT --> FRAUD[Fraud & Inconsistency Detector]
    RULES --> LLM[LLM Clause Reasoning Layer]
    FRAUD --> LLM
    LLM --> AUDIT[(Immutable Audit Log)]
    LLM --> API
```

---

## 2. Implemented Module & Data Map

- **Data Layout**:
  - `data/` *(local, git-ignored & `.vercelignore`d)*: `claims/CLM001..CLM060/` (286 PDFs/JPGs), `policies/`, `claims_index.json`, `gold_set_20.json`, `ocr_cache/` (SHA-256 cached OCR text), `soap_cache.json`, `audit_log.jsonl`.
  - Root `claims_index.json`, `gold_set_20.json`, `seed_decisions.json`, `policies/`: committed metadata & pre-adjudicated snapshot used by Vercel serverless (`bom1`) and CI/sandbox tests.
- `api/index.py`, `vercel.json`, `docker-compose.yml`: Vercel Python 3.12 entrypoint (`bom1` Mumbai) with `__path` rewrite restoration, writable `/tmp` paths, `SYNC_EVAL_HOOK=true`, and optional on-prem Docker Compose stack.
- `src/storage/postgres_store.py`: Optional zero-dependency-fallback PostgreSQL store (`DATABASE_URL` in Mumbai `ap-south-1`) for durable audit events and eval/upload job persistence across cold starts.
- `src/adapters/upload_supabase.py`: Zero-dependency uploader syncing `data/claims/` (286 scans) to Supabase Mumbai (`ap-south-1`) storage.
- `src/config.py`: Env-driven `AppConfig` & `SOAPConfig` with zero-dependency `.env` loader and `resolve_data_path()` fallback.
- `src/adapters/soap/`: Core v1 `SOAPClient` (`POST /core`, `SOAPAction`, `Login`, `GetPolicy`, idempotent `SubmitClaimDecision`, `GetClaimStatus`, single-flight session refresh, retry/backoff, circuit breaker, TTL cache), `MemberProfile`, and typed SOAP exceptions.
- `src/adapters/claims_loader.py` & `data_sync.py`: `claims_index.json` / `gold_set_20.json` loaders and resumable Drive sync helper.
- `src/ingestion/`:
  - `models.py`: `PageDocument`, `BillLineItem`, `ExtractedClaimData`, `IngestionJob`.
  - `dedup.py`: 3-tier deduplication (`exact_bytes` SHA-256 → `normalized_text` SHA-256 → `near_duplicate_text` token Jaccard similarity).
  - `preprocessor.py`: PDF splitting (`pypdf` optional hook) and image preprocessing (`Pillow` EXIF/contrast optional hook) with graceful stdlib fallback.
  - `gemini_ocr.py`: Live `GeminiVisionOCRProvider` with multi-model fallback (`gemini-3.1-flash-lite` → `3-flash-preview` → `3.5-flash`) & SHA-256 disk cache.
  - `extractor.py`: Document-type classifier, bill line-item categorizer (aligned with Clauses 4.1/4.2/5.1), regex entity parser, and `LocalTextOCRProvider`.
  - `queue.py`: Bounded thread-pool `IngestionQueue` with per-job progress, error capture, and completion timestamps.

- `src/rules/`:
  - `policies.py`: Modular `POLICY_REGISTRY` (`Starr Smart Health`, `Starr Family Floater`, `Starr Senior Care`) + category sets.
  - `models.py`: `CalculationStep`, `RuleEvaluation`.
  - `engine.py`: Deterministic `evaluate_claim_rules` enforcing policy order (Cl. 5.2 → 3.1 → 3.2 → 5.1 → 4.1/4.2 → 4.3 → 6.1 → 1.3) with zero LLM math.

- `src/fraud/`:
  - `models.py`: `FraudSignal`, `FraudReport`.
  - `detector.py`: `CrossClaimIndex` + `detect_fraud_and_inconsistencies` (Clause 7.4 signals mapped to `info` / `query` / `reject`).

- `src/reasoning/`:
  - `models.py`: `AdjudicationResult`, `AuditEvent`.
  - `synthesizer.py`: `synthesize_adjudication` + optional `ReasonLLMProvider` with strict clause-citation and zero-LLM-math guardrails.
  - `audit_log.py`: Thread-safe append-only JSONL `ImmutableAuditLog` with SHA-256 hash chaining and `verify_integrity()`.
- `src/pipeline.py`: `ClaimsCopilotPipeline` end-to-end orchestrator (SOAP → Rules → Fraud → Reasoning → Audit Log) + `record_officer_override()`.

- `src/api/server.py` & `src/ui/index.html`: Zero-dependency Officer Workbench REST API + UI featuring:
  - Public Landing Page + Privacy Policy / Terms modal (`#legalModal`)
  - HMAC-signed `HttpOnly; SameSite=Lax` session auth
  - Collapsible sidebar (`+ Create Claim` → `POST /api/claims/upload` & `GET /api/claims/upload/{claim_id}`)
  - Claims queue with custom themed dropdowns, `field_sources` click-to-preview modal, `JSON` & print-ready `PDF` report exports, M7 `network` toggle (`POST /api/claims/{claim_id}/network`), officer overrides, and live audit chain verification
  - Gemini-style **Claims Assistant** + inline queue quick-ask bar (`POST /api/copilot/ask` grounded strictly on deterministic facts)
  - Exact M7 test hook (`POST /api/eval/claims`, `GET /api/eval/claims`, `GET /api/eval/claims/{claim_id}`).

---

## 3. Core Data Model

- **MemberProfile** (from SOAP): `policy_number`, `plan_name` (`Starr Smart Health` | `Starr Family Floater` | `Starr Senior Care`), `age`, `sum_insured`, `first_policy_start_date`.
- **ClaimBundle**: `claim_id`, `policy_number`, `files[]`, `dedup_pages[]`, `extracted_entities`, `field_sources{}`.
- **ExtractedEntities**: `patient_name`, `hospital_name`, `admission_date`, `discharge_date`, `diagnosis`, `is_accident`, `room_type` (`normal` | `icu`), `room_rent_per_day`, `days`, `line_items[]`, `total_billed`.
- **RuleEvaluation**: `rules_version` (`v1` | `v2`), `claim_type` (`inpatient` | `daycare`), `network` (`true` | `false` | `null`), `waiting_period_ok`, `non_payable_deductions`, `proportionate_deduction`, `cataract_sublimit_applied`, `copay_amount`, `payable_amount`, `cited_clauses[]`, `calculation_trace[]`.
- **FraudSignals**: `duplicate_pages[]`, `inconsistencies[]`, `tampering_flags[]`, `severity` (`none` | `query` | `reject`), `fraud_flags[]`.
- **AdjudicationResult**: `claim_id`, `decision` (`approve` | `partial` | `reject` | `query`), `payable_amount`, `rules_version`, `claim_type`, `reason`, `policy_clauses[]`, `audit_id`.

---

## 4. Key Design Trade-offs

1. **Deterministic Rules Engine vs. LLM Math**:
   - All financial calculations (proportionate deduction, non-payable exclusions, cataract sub-limit, co-pay, and M7 `v2` day-care / non-network rules) are executed in deterministic Python code (`src/rules/engine.py`) to guarantee 0% arithmetic hallucination and reproducible auditability.
2. **SOAP Resilience (Session Expiry + 2–6s Latency)**:
   - The SOAP adapter (`src/adapters/soap/client.py`) caches member lookups with TTL, uses single-flight session refresh on `SESSION_EXPIRED` or proactively before the 25-call limit, retries `SYSTEM_BUSY` with bounded exponential backoff + jitter, uses a circuit breaker, and supports idempotent `SubmitClaimDecision` via `RequestId`.
3. **Modular Policy & Date-Versioned Rules Registry**:
   - Policy parameters (room rent %, fixed caps, sub-limits, co-pay thresholds) live in `POLICY_REGISTRY`. M7 uses `rules_version` (`v1` `< 2027-01-01`, `v2` `>= 2027-01-01`), pinned per claim so in-flight queued claims never break mid-processing.
4. **Serverless vs. On-Prem Storage**:
   - Live demo deploys to Vercel `bom1` (Mumbai) with `SYNC_EVAL_HOOK=true` and `/tmp` job persistence so `GET /api/eval/claims/{id}` never stalls on frozen background threads. Full on-prem deployment uses `Dockerfile` / `docker-compose.yml` with persistent volumes and async worker queues.

---

## 5. Discovery, Rollout Plan & India Data Residency (M1)

### Pilot Rollout (5 Claims Officers → 40,000 Claims/Month)
1. **Week 1 — Shadow Mode (5 officers, 200 claims/week)**: Copilot runs silently alongside officers; zero auto-approvals. Track payable MAE, clause recall, and false-positive fraud rate.
2. **Week 2–3 — Human-in-the-Loop Copilot (5 officers, 1,000 claims/week)**: Officers review pre-populated fields, deterministic calculation trace, and cited clauses; every override is logged to the hash-chained `ImmutableAuditLog` to refine extraction prompts.
3. **Week 4+ — Controlled Scale (40,000 claims/month)**: Enable straight-through routing only for low-value, clean `approve` claims with zero fraud flags and 100% extraction confidence; keep `partial`, `query`, and `reject` under officer sign-off.

### Success Metrics
| Metric | Baseline (Manual) | Pilot Target | Current (`gold_set_20.json`) |
|---|---|---|---|
| **Turnaround Time (TAT)** | 4 days | < 1 day (auto-triage < 30s) | ~8–15s/claim (cached OCR: ~1s) |
| **Decision Accuracy** | — | >= 95% | **100.0% (20/20)** |
| **Payable Amount MAE** | — | < INR 500 | **INR 0.10** (18/20 exact, 20/20 ±₹1) |
| **Clause Citation Recall** | — | >= 95% | **100.0%** |
| **Planted Fraud Recall / FP Rate** | — | >= 95% / < 5% | **2/2 (100%) / 0 FP** |

### Risk Register & Mitigations
| Risk | Impact | Mitigation |
|---|---|---|
| **LLM arithmetic hallucination** | Incorrect payouts / IRDAI audit failure | Zero LLM math; all calculations deterministic in `src/rules/engine.py` |
| **Legacy SOAP expiry / 2–6s latency / outages** | Stalled queue / duplicate submissions | Single-flight refresh, TTL cache, exponential backoff, circuit breaker, idempotent `RequestId` |
| **OCR errors / quota 429 on blurry scans** | Wrong line items or failed jobs | Multi-model fallback (`gemini-3.1-flash-lite` → `3-flash-preview` → `3.5-flash`), SHA-256 disk cache, officer field review |
| **Mid-week policy changes breaking queued claims** | Inconsistent payouts | Date-versioned `rules_version` (`v1` vs `v2`) pinned in outputs & audit log |
| **PII / data-residency breach** | Regulatory penalty | India-region hosting (`bom1` / `ap-south-1`), zero secrets/PII in Git or logs, append-only hash-chained audit trail |

### India Data Residency Approach
- All compute configured for **Mumbai, India** (`vercel.json` `regions: ["bom1"]`, `DATA_RESIDENCY_REGION=ap-south-1`, `docker-compose.yml` for Starr's on-prem VPC/DC).
- Raw claim documents (`data/claims/`) and `.env` are strictly git-ignored; remote object storage hooks (`CLAIMS_FILE_BASE_URL`) expect a private Mumbai S3/CloudFront/Blob bucket with signed URLs.
- Production database migration path: local SQLite → managed PostgreSQL in `ap-south-1` (Mumbai) with encryption at rest and TLS in transit, aligned with India's DPDP Act.
