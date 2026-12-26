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

## 2. Implemented Module Map (Phases 0–2)

- `src/config.py`: Env-driven `AppConfig` & `SOAPConfig` with zero-dependency `.env` loader.
- `src/adapters/soap/`: `SOAPClient` (single-flight session refresh, retry/backoff + jitter, circuit breaker, memory/disk TTL cache), `MemberProfile`, and typed SOAP exceptions.
- `src/adapters/claims_loader.py` & `data_sync.py`: `claims_index.json` / `gold_set_20.json` loaders and resumable Drive sync helper.
- `src/ingestion/`:
  - `models.py`: `PageDocument`, `BillLineItem`, `ExtractedClaimData`, `IngestionJob`.
  - `dedup.py`: 3-tier deduplication (`exact_bytes` SHA-256 → `normalized_text` SHA-256 → `near_duplicate_text` token Jaccard similarity).
  - `preprocessor.py`: PDF splitting (`pypdf` optional hook) and image preprocessing (`Pillow` EXIF/contrast optional hook) with graceful stdlib fallback.
  - `extractor.py`: Document-type classifier, bill line-item categorizer (aligned with Clauses 4.1/4.2/5.1), regex entity parser, and pluggable `OCRProvider` protocol.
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

- `src/api/server.py` & `src/ui/index.html`: Zero-dependency Officer Workbench REST API + UI with HMAC-signed `HttpOnly; SameSite=Lax` session cookies, claims queue/filter, detail pane (`rules_version`, `claim_type`, `network` selector + re-run), officer override form, live audit chain verification, and M7 test hook (`POST /api/eval/claims`, `GET /api/eval/claims`, `GET /api/eval/claims/{claim_id}`).

---

## 3. Core Data Model (Draft)

- **MemberProfile** (from SOAP): `policy_number`, `plan_name` (`Starr Smart Health` | `Starr Family Floater` | `Starr Senior Care`), `age`, `sum_insured`, `first_policy_start_date`.
- **ClaimBundle**: `claim_id`, `policy_number`, `files[]`, `dedup_pages[]`, `extracted_entities`.
- **ExtractedEntities**: `patient_name`, `hospital_name`, `admission_date`, `discharge_date`, `diagnosis`, `is_accident`, `room_type` (`normal` | `icu`), `room_rent_per_day`, `days`, `line_items[]`, `total_billed`.
- **RuleEvaluation**: `waiting_period_ok`, `non_payable_deductions`, `proportionate_deduction`, `cataract_sublimit_applied`, `copay_amount`, `payable_amount`, `cited_clauses[]`, `calculation_trace[]`.
- **FraudSignals**: `duplicate_pages[]`, `inconsistencies[]`, `tampering_flags[]`, `severity` (`none` | `query` | `reject`).
- **AdjudicationResult**: `claim_id`, `decision` (`approve` | `partial` | `reject` | `query`), `payable_amount`, `reason`, `policy_clauses[]`, `audit_id`.

---

## 3. Key Design Trade-offs

1. **Deterministic Rules Engine vs. LLM Math**:
   - All financial calculations (proportionate deduction, non-payable exclusions, cataract sub-limit, co-pay) are executed in deterministic Python/TS code to guarantee 0% arithmetic hallucination and reproducible auditability.
2. **SOAP Resilience (Session Expiry + 2–6s Latency)**:
   - The SOAP adapter caches member lookups in-memory/DB with TTL, uses single-flight session refresh on token expiry, and applies bounded exponential backoff retries.
3. **Modular Policy & Prompt Registry**:
   - Policy parameters (room rent %, fixed caps, sub-limits, co-pay thresholds) are stored as structured configs rather than hardcoded branches, enabling rapid mid-week scope updates.
4. **India-Compliant Data Residency**:
   - Designed for deployment in India regions (`ap-south-1`), avoiding external PII logging and keeping audit logs local/regional.
