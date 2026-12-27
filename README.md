# Starr Health Claims Copilot

Automated health insurance claims adjudication copilot for **India AI Open (Round 2, FDE Scale)**.

> **Live Deployment & Demo Officer Login (Incognito-Ready)**
> - **Live URL:** [https://starr-health-claims-copilot-phi.vercel.app](https://starr-health-claims-copilot-phi.vercel.app) *(region: `bom1` Mumbai)*
> - **Username:** `officer@starrhealth.local`
> - **Password:** `StarrDemo@2026`
> *(Dedicated demo credentials only — no personal passwords. Server uses signed `HttpOnly; SameSite=Lax` cookies.)*

---

## Overview

Starr Health Claims Copilot processes messy multi-document health insurance claims (scanned PDFs, phone photos, duplicated pages, and potentially tampered/inconsistent documents), integrates with a legacy SOAP member-lookup service, applies deterministic policy rules across **Starr Smart Health**, **Starr Family Floater**, and **Starr Senior Care**, and surfaces clause-cited decisions (`approve`, `partial`, `reject`, `query`) in an Officer Workbench UI.

---

## Setup

1. **Clone & configure environment**:
   ```bash
   cp .env.example .env
   # Fill in SOAP_URL, LLM_API_KEY, and other required values in .env
   ```
2. **Run local testing sandbox** (no external dependencies required for Phase 0):
   ```bash
   python sandbox/smoke_test.py
   python sandbox/run_evals.py
   ```
3. **Start mock SOAP server** (optional standalone mode):
   ```bash
   python sandbox/mock_soap_server.py
   ```

### 4. Start the Officer Workbench UI (incognito-ready)
```bash
export WORKBENCH_ADMIN_USER=officer@starrhealth.local
export WORKBENCH_ADMIN_PASSWORD=your-demo-password
export SESSION_SECRET=$(python -c "import secrets; print(secrets.token_hex(32))")
python -m src.api.server
# Open http://127.0.0.1:3000 in a fresh incognito window
```

### 5. Sync Claims & Run Batch Adjudication
```bash
python -m src.adapters.data_sync --all
python -m src.batch_run --out data/adjudications_60.json
```

### Test Logins
- **Legacy SOAP Service**: configured via `SOAP_USERNAME` / `SOAP_PASSWORD` in `.env` (see brief for sandbox credentials).
- **Officer Workbench UI**: configured via `WORKBENCH_ADMIN_USER` / `WORKBENCH_ADMIN_PASSWORD` in `.env` (HMAC-SHA256 signed `HttpOnly; SameSite=Lax` cookie, incognito-ready).

---

## Feature Status

| Subsystem | Status | Notes |
|---|---|---|
| Phase 0: Operating Manual & Sandbox | Complete | `AGENTS.md`, `TASKS.md`, `sandbox/` |
| Phase 1: SOAP Core Adapter | Complete (live verified) | Core v1 (`POST /core`, `SOAPAction`, `Login`, `GetPolicy`, idempotent `SubmitClaimDecision`, `GetClaimStatus`), single-flight refresh, retry/backoff, circuit breaker, TTL cache |
| Phase 2: Async Ingestion & OCR + Dedup | Complete (live verified) | Async `IngestionQueue`, PDF/image preprocessor, 3-tier dedup, `GeminiVisionOCRProvider` with multi-model fallback & SHA-256 disk cache |
| Phase 3: Deterministic Rules Engine | Complete (live verified) | `POLICY_REGISTRY` + `evaluate_claim_rules` covering Clauses 1.3, 3.1, 3.2, 4.1, 4.2, 4.3, 5.1, 5.2, 6.1, 7.1 with exact calendar 24m math |
| Phase 4: Fraud & Inconsistency Detection | Complete (live verified) | Clause 7.4 detector mapping to canonical `fraud_flags` (`duplicate_bill`, `impossible_dates`, `total_mismatch`, `name_age_mismatch`) |
| Phase 5: LLM Reasoning & Audit Log | Complete (live verified) | Grounded synthesizer + clause guardrail, SHA-256 hash-chained `ImmutableAuditLog`, `ClaimsCopilotPipeline` E2E orchestrator |
| Phase 6: Officer Workbench UI & API | Complete (live on Vercel) | Zero-dependency UI + REST API (`bom1` Mumbai), HttpOnly signed cookie auth, collapsible sidebar, custom dropdowns, calculation breakdown table, `CLAIMS_FILE_BASE_URL` |
| Phase 8: M7 Change Request (`v2` Rules) | Complete (live verified) | Date-versioned `v1`/`v2` (`2027-01-01`), day-care Cl. 4.1/4.2 bypass, non-network 15% co-pay (30% cap), exact `POST`/`GET /api/eval/claims`, UI network toggle |
| Phase 9: M2 Upload, M5 Source Links, G1 F1 & Exports | Complete (live verified) | `+ Create Claim` (`POST /api/claims/upload`), `field_sources` click-to-preview modal links, `Avg TAT` KPI (`19.19s`), `98.0%` Macro Field F1, `JSON` & print-ready `PDF` report exports |
| Phase 10: 60/60 Seed, AI Assistant, Postgres & Hindi | Complete (live verified) | All **60/60** claims pre-loaded (`approve: 23`, `partial: 21`, `query: 7`, `reject: 9`), Gemini-style `Claims Assistant` (`POST /api/copilot/ask`) + quick-ask bar, optional Mumbai Postgres store, Devanagari/Hindi OCR normalizer, Dark/Light mode, Public Landing Page |

---

## Evaluation Scorecards

### 1. Live `gold_set_20.json` (Real Scanned PDFs + Phone Photos + Live Core v1 SOAP)
| Metric | Baseline Stub | **Final Live Pipeline** |
|---|---|---|
| **Decision Accuracy** | `10.0%` (`2/20`) | **`100.0%` (`20/20`)** |
| **Exact Payable Match** | `0 / 20` | **`18 / 20`** (`20/20` within `INR 1`) |
| **Payable Amount MAE** | `INR 57,450.75` | **`INR 0.10`** |
| **Clause Citation Recall** | `0.0%` | **`100.0%`** |
| **Planted Fraud Caught** | `0 / 2` | **`2 / 2`** (`CLM008` `total_mismatch`, `CLM016` `impossible_dates`), `0` false positives |

### 2. M7 Evaluation Scorecard (`sandbox/m7_eval_cases.json`)

Run reproducibly with `python sandbox/run_evals.py --m7`:

| Mode | Exact Match | Payable Amount MAE (INR) | Notes |
|---|---|---|---|
| **Before** (`v1` only) | `1 / 6` (16.7%) | `INR 9,638.83` | Only `M7-01` (pre-2027 control) passed |
| **After** (date-versioned `v1`/`v2`) | **`6 / 6` (100.0%)** | **`INR 0.00`** | Day-care Cl. 4.1/4.2 bypass + non-network 15% co-pay (30% cap) |

### 3. Field-Level Extraction F1 (`python sandbox/run_evals.py --fields`)
| Field | Precision | Recall | F1 |
|---|---|---|---|
| `patient_name` | `100.0%` | `100.0%` | **`100.0%`** |
| `admission_date` | `100.0%` | `100.0%` | **`100.0%`** |
| `discharge_date` | `95.0%` | `95.0%` | **`95.0%`** *(1 planted fraud: `CLM016`)* |
| `diagnosis` | `100.0%` | `100.0%` | **`100.0%`** |
| `total_billed` | `95.0%` | `95.0%` | **`95.0%`** *(1 planted fraud: `CLM008`)* |
| **Macro-Avg F1** | — | — | **`98.0%`** |

### 4. Cost & Latency Estimates (G1)
- **Vision OCR (`gemini-3.1-flash-lite`)**: ~1–3s/page cold (instant `<5ms` from SHA-256 cache on re-runs); ~₹0.15–₹0.60 per 5-page claim on paid tier (free tier used in dev).
- **SOAP Core v1 (`GetPolicy`)**: 2–6s uncached (mock/hosted latency); `<1ms` on TTL cache hit.
- **Deterministic Rules + Fraud + Audit Log**: `<5ms` per claim (zero LLM cost).

See [CHANGELOG.md](./CHANGELOG.md) for full M7 rollout safety details (in-flight queue pinning via `rules_version`). See [ARCHITECTURE.md](./ARCHITECTURE.md) for the M1 5-officer pilot rollout plan, risk register, and India data residency design.

---

## 60-Second Evaluator Quick Tour

1. Open **[https://starr-health-claims-copilot-phi.vercel.app](https://starr-health-claims-copilot-phi.vercel.app)** in a fresh **incognito** window to view the public **Landing Page** (benchmarks, architecture, Privacy Policy / Terms modal).
2. Click **`Sign in`** and enter **`officer@starrhealth.local`** / **`StarrDemo@2026`** (protected by signed `HttpOnly; SameSite=Lax` cookies).
3. Inspect the **KPI Bar** (`60` claims pre-loaded: `23` Approve · `21` Partial · `7` Query · `9` Reject · `Avg TAT: 19.19s` vs 4-day SLA · `Audit Chain: VERIFIED`).
4. Click **`CLM008`** (planted `total_mismatch` fraud) or **`CLM016`** (planted `impossible_dates` fraud):
   - Click any **Source Page** link (`scan_01.pdf`, `IMG_5569.jpg`, etc.) to open the real PDF/JPG inside the **in-app preview modal** (with `Download` & `Open in tab`), served from Mumbai `ap-south-1` storage.
   - Inspect the **Deterministic Calculation Breakdown** table, cited clauses, and export **`JSON`** or print-ready **`PDF`** reports.
   - Use the **Claims AI Quick-Ask bar** above the queue or click the **Robot icon** in the top bar for the full Gemini-style **Claims Assistant** (`POST /api/copilot/ask`).
5. Click **`+ Create Claim`** in the sidebar to upload new PDF/image/text claims (`POST /api/claims/upload`), toggle **Light / Dark Mode**, or switch tabs (**Fraud Alerts**, **Audit Log**, **Policy Rules v1/v2**).

### Walkthrough Answers
- **What stayed out of the LLM and why?** All financial math & eligibility (Cl. `1.3`, `3.1`, `3.2`, `4.1`–`4.3`, `5.1`, `5.2`, `6.1`, and M7 `v2` day-care / non-network co-pay) run deterministically in `src/rules/engine.py`. LLMs only transcribe documents and optionally rephrase explanations (verified by a strict clause-citation guardrail).
- **How can an officer trust a number?** Every claim exposes a line-by-line calculation trace, exact policy clause citations, clickable source-page document previews, Clause `7.4` fraud flags, and a SHA-256 hash-chained `ImmutableAuditLog` (including logged overrides).
- **How was M7 rolled out without breaking queued claims?** Rules are date-versioned by `admission_date` (`v1` `< 2027-01-01`, `v2` `>= 2027-01-01`) and `rules_version` is pinned in every adjudication result and audit event — verified with `6/6` exact M7 evals (`INR 0.00` MAE).

---

## AI Usage Log

| Date | Tool / Model | Purpose | Human Verification |
|---|---|---|---|
| 2026-12-27 | Antigravity (Gemini) | Batch-processed all 60/60 claims (`seed_decisions.json`), added Supabase `ap-south-1` storage uploader, `PostgresStore`, Devanagari/Hindi OCR normalizer, `+ Create Claim` (`POST /api/claims/upload`), Gemini-style `Claims Assistant` (`POST /api/copilot/ask`), JSON/PDF exports, Landing Page & full UI polish | Verified `smoke_test.py` (`12/12` pass), live Vercel E2E (`POST/GET /api/eval/claims`, `POST /api/claims/upload`, `POST /api/copilot/ask`), zero secrets in Git history |
| 2026-12-26 | Antigravity (Gemini) | Upgraded SOAP adapter to live Core v1 contract, calibrated `GeminiVisionOCRProvider` on real scans (`20/20` gold-set decision, `INR 0.10` MAE), implemented M7 `v1`/`v2` rules (`2027-01-01` cutover), deployed to Vercel `bom1` | Verified `run_evals.py --m7` (`6/6` exact, `INR 0.00` MAE), `run_evals.py --fields` (`98.0%` Macro F1), and live CloudFront SOAP |
| 2026-12-25 | Antigravity (Gemini) | Bootstrapped repo (`AGENTS.md`, `TASKS.md`, `ARCHITECTURE.md`, `sandbox/`), built Phases 1–7 (SOAP adapter, async ingestion, 3-tier dedup, deterministic rules, fraud signals, audit log, Workbench UI/API, Dockerfile) | Verified `smoke_test.py` (`10/10` pass), zero hardcoded secrets, full 20-claim eval diff |
