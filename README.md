# Starr Health Claims Copilot

Automated health insurance claims adjudication copilot for **India AI Open (Round 2, FDE Scale)**.

> **Demo Officer Login (Incognito-Ready)**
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
| Phase 1: SOAP Core Adapter | Complete (mock verified) | Single-flight session refresh, retry/backoff, circuit breaker, TTL cache, Drive sync helper (live `SOAP_URL` pending) |
| Phase 2: Async Ingestion & OCR + Dedup | Complete | Async `IngestionQueue`, PDF/image preprocessor, 3-tier dedup, doc/line-item extractor, pluggable `OCRProvider` |
| Phase 3: Deterministic Rules Engine | Complete | `POLICY_REGISTRY` + `evaluate_claim_rules` covering Clauses 1.3, 3.1, 3.2, 4.1, 4.2, 4.3, 5.1, 5.2, 6.1, 7.1 |
| Phase 4: Fraud & Inconsistency Detection | Complete | Clause 7.4 detector: cross-claim reused bills, date/total/name/policy mismatches, tampering flags (`query`/`reject`) |
| Phase 5: LLM Reasoning & Audit Log | Complete | Grounded synthesizer + clause guardrail, SHA-256 hash-chained `ImmutableAuditLog`, `ClaimsCopilotPipeline` E2E orchestrator |
| Phase 6: Officer Workbench UI & API | Complete (local) | Zero-dependency UI (`src/ui/index.html`) + REST API (`src/api/server.py`) with HttpOnly signed cookie auth |
| Phase 8: M7 Change Request (`v2` Rules) | Complete | Date-versioned `v1`/`v2` (`2027-01-01`), day-care Cl. 4.1/4.2 bypass, non-network 15% co-pay (30% cap), `POST`/`GET /api/eval/claims`, UI network toggle |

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

See [CHANGELOG.md](file:///c:/Users/satya/Downloads/Projects/starr-health-claims-copilot/CHANGELOG.md) for full M7 rollout safety details (in-flight queue pinning via `rules_version`).

---

## AI Usage Log

| Date | Tool / Model | Purpose | Human Verification |
|---|---|---|---|
| 2026-12-25 | Antigravity (Gemini) | Built Phase 3 rules engine, Phase 4 fraud detector, Phase 5 reasoning/audit log/pipeline, Phase 6 Officer Workbench UI & API, Phase 7 batch runner & Dockerfile, full audit & secret scrub | Verified `smoke_test.py` (10/10 pass), zero hardcoded secrets, full 20-claim eval diff |
| 2026-12-25 | Antigravity (Gemini) | Built Phase 1 SOAP adapter & claims loader and Phase 2 async ingestion, 3-tier dedup, and extractor | Verified `smoke_test.py` (7/7 pass) and synced `TASKS.md`, `README.md`, `ARCHITECTURE.md` |
| 2026-12-25 | Antigravity (Gemini) | Bootstrapped `AGENTS.md`, `TASKS.md`, `ARCHITECTURE.md`, project scaffold, and `sandbox/` test harness | Verified policy PDFs, `gold_set_20.json`, and ran `smoke_test.py` + `run_evals.py` |
