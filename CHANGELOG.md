# CHANGELOG.md — Starr Health Claims Copilot

All notable scope changes and rule-version updates are documented here.

---

## [v2.1 — Workbench, Multi-File Upload, Claims Assistant & Exports] — 2026-12-27

### Added & Improved
1. **Multi-File Claim Upload (`M2`)**:
   - Added `POST /api/claims/upload` & `GET /api/claims/upload/{claim_id}` (authenticated, `/tmp`-compatible on Vercel serverless) plus the **`+ Create Claim`** modal in the sidebar so officers can upload multiple PDFs, images, or text scans end-to-end.
2. **Gemini-Style Claims Assistant (`Bonus`)**:
   - Added `POST /api/copilot/ask` synthesizing natural-language answers via `gemini-3.1-flash-lite` (with automatic deterministic fallback) strictly grounded on deterministic rules and portfolio facts.
   - Added a compact **Claims AI quick-ask bar** above the queue, a topbar **Robot toggle**, bottom-up chat bubbles with typing indicator & typewriter reveal, `Copy`, `Clear`, and 3-dot `Delete`.
3. **60/60 Seed Snapshot, Mumbai Storage & Bonus Adapters**:
   - Pre-loaded all 60 claims (`seed_decisions.json`), uploaded all 286 scans to Supabase Mumbai (`ap-south-1`), added `PostgresStore` (`src/storage/postgres_store.py`), and added Devanagari/Hindi OCR term normalization (`src/ingestion/extractor.py`).
4. **UI/UX, Exports & Public Landing Page**:
   - Added public landing page with SVG logo/favicon, Privacy Policy & Terms modal, Dark/Light mode, collapsible sidebar, custom themed `.cselect` dropdowns, in-app PDF/image preview modal with `Download`, and `JSON` + print-ready `PDF` adjudication report exports.

---

## [M7 — Rules v2] — 2026-12-26

### What Changed
1. **Date-versioned rules engine (`v1` vs `v2`)** (`src/rules/policies.py`, `src/rules/engine.py`):
   - Claims with `admission_date < 2027-01-01` (or missing) continue using **`v1`** (existing policy rules unchanged).
   - Claims with `admission_date >= 2027-01-01` use **`v2`**, which enables both changes below.
   - Every adjudication output and audit log event pins the resolved `rules_version`.
2. **New claim type: `daycare`** (Change 1):
   - Classifies a claim as `"daycare"` when the discharge summary mentions `"day care"` / `"day-care"` OR `admission_date == discharge_date` (same-day procedures: cataract, dialysis, chemotherapy, lithotripsy, tonsillectomy, endoscopic procedures).
   - For `v2` `"daycare"` claims: bypasses **Clause 4.1** (room rent cap) and **Clause 4.2** (proportionate deduction).
   - Still enforces **Clause 5.1** (non-payables), **Clauses 3.1/3.2** (waiting periods), **Clause 4.3** (cataract sub-limit), and **Clause 6.1** (co-pay).
   - Exposed `"claim_type": "inpatient" | "daycare"` in the Officer Workbench UI, decision reason text, and `/api/eval/claims` result.
3. **New co-pay rule: Non-network hospital (`15%`, `30%` combined cap)** (Change 2):
   - Reads `"network": true | false | unknown` from the `/api/eval/claims` payload or hospital record.
   - Officer Workbench UI displays network status and lets an officer set `network` (`true`/`false`) when unknown and re-run adjudication (`POST /api/claims/{claim_id}/network`).
   - For `v2` claims where `network is False`: adds `15%` co-pay on top of any plan/age co-pay (`Smart Health 10% at 61+`, `Senior Care 20%`, `Family Floater 0%`), capped at **`30%` total** (e.g., Senior `20% + 15% = 35%` → `30%`, `₹50,000` → `₹35,000`).
   - Applied after all other deductions and sub-limits.
4. **Exact test hook contract aligned** (`src/api/server.py`):
   - `POST /api/eval/claims` downloads `files[]` URLs, queues claim asynchronously, returns `{"status_url"}` (gated by `ENABLE_EVAL_HOOK=true`).
   - `GET /api/eval/claims/{claim_id}` returns exact `status` (`queued|processing|ready|failed`) and `result` (`decision`, `payable_amount`, `claim_type`, `fields`, canonical `fraud_flags`).

### Why
Client change request M7 for Starr Health's new policy year beginning **1 Jan 2027**: reflect modern under-24-hour day-care treatments fairly (no room-stay caps) and incentivize network hospital utilization via a capped 15% non-network co-pay.

### Rollout Safety (In-Flight Queue)
- **Zero disruption to queued/historical claims**: `rules_version` is resolved deterministically from `admission_date` and **pinned** inside `RuleEvaluation`, `AdjudicationResult`, and the SHA-256 hash-chained `ImmutableAuditLog`.
- Claims admitted before `2027-01-01` (including `gold_set_20.json`) remain on `v1`, and officer re-runs (e.g., setting `network` status) preserve the claim's originally pinned `rules_version`.
