# AGENTS.md — Starr Health Claims Copilot Operating Manual

This document is the permanent operating manual for the **Starr Health Claims Copilot** (India AI Open — Round 2, FDE Scale, 5-Day Challenge). Every AI session and engineer working on this repository must follow these rules strictly.

---

## 1. Task Tracking Protocol

1. **Read `TASKS.md` first**: Always read `TASKS.md` at the start of every session/task before writing code.
2. **Update status live**:
   - Mark active tasks as `[/]` (in progress).
   - Mark completed tasks as `[x]` **only** after passing the Testing & Sandbox Gate (Section 3).
   - Mark skipped or blocked tasks appropriately and note why.
3. **Mid-Week Scope Changes**:
   - Whenever requirements change mid-week, add a dated entry under `## Scope Changes & Changelog` in `TASKS.md`.
   - Dynamically insert new subtasks into the appropriate phase in `TASKS.md` without deleting or overwriting completed `[x]` history.
   - Keep rules, prompts, and adapters modular so policy/API/UI changes can be swapped cleanly.

---

## 2. Architecture & Coding Rules

1. **No Financial Math in LLMs**:
   - NEVER compute room rent caps, proportionate deductions (Clause 4.2), non-payable item deductions (Clause 5.1), cataract sub-limits (Clause 4.3), or co-payments (Clause 6.1) inside an LLM prompt.
   - ALL arithmetic must live in the **deterministic rules engine** (`src/rules/`). The LLM may only extract structured line items, classify document types/diagnoses, and generate human-readable explanations grounded in the deterministic output.
2. **Mandatory Policy Clause Citations**:
   - Every adjudication decision (`approve`, `partial`, `reject`, `query`) MUST cite exact policy clause numbers (e.g., `3.1`, `3.2`, `4.1`, `4.2`, `4.3`, `5.1`, `5.2`, `6.1`, `7.4`).
3. **Exact Endpoints & Tool Names**:
   - NEVER rename, alias, or alter required API endpoints, request/response schemas, or tool names specified in the brief.
   - Required endpoints:
     - `POST /api/eval/claims` — accepts `{"claim_id", "policy_number", "files": ["<url>", ...], "network": true|false}`, downloads files, queues claim asynchronously, returns `{"status_url": "/api/eval/claims/<claim_id>"}` (gated by `ENABLE_EVAL_HOOK=true`).
     - `GET /api/eval/claims/<claim_id>` — returns `{"status": "queued|processing|ready|failed", "result": {"decision": "approve|partial|reject|query", "payable_amount", "claim_type": "inpatient|daycare", "fields": {"patient_name", "admission_date", "discharge_date", "diagnosis", "total_billed"}, "fraud_flags": ["duplicate_bill|impossible_dates|total_mismatch|name_age_mismatch"]}}`.
   - Core SOAP sandbox URL: `https://d1zpa9eaxy19y4.cloudfront.net` (configured via `SOAP_URL` in `.env`, credentials strictly in `.env`).
4. **Zero Secrets in Code or Git**:
   - NEVER hardcode credentials, SOAP passwords, or API keys in source files, tests, or commit history.
   - Load all configuration from environment variables.
   - Update `.env.example` immediately whenever a new environment variable is introduced.
5. **Data Residency & Modularity**:
   - Design storage, logging, and inference configuration to support India-compliant data residency (`bom1` / `ap-south-1` Mumbai, no PII leakage to unapproved logs).
   - Keep SOAP adapter, OCR/Vision ingestion, deterministic rules, fraud signals, and LLM reasoning decoupled behind clean interfaces.
6. **Canonical Data Layout**:
   - Local raw claims & caches live under **`data/`** (git-ignored & `.vercelignore`d): `data/claims/CLMxxx/`, `data/policies/`, `data/claims_index.json`, `data/gold_set_20.json`, `data/ocr_cache/`, `data/soap_cache.json`, `data/audit_log.jsonl`.
   - Committed root copies (`claims_index.json`, `gold_set_20.json`, `policies/`) exist solely for serverless deploys (Vercel `bom1`) and reproducible offline tests — never commit raw claim scans or `.env`.
   - Use `src/config.py` (`resolve_data_path`) rather than hardcoding paths.

---

## 3. Testing & Sandbox Gate

Before marking **any** feature `[x]` in `TASKS.md`:
1. Run `python sandbox/smoke_test.py` and confirm all smoke tests pass.
2. Run `python sandbox/run_evals.py` against `gold_set_20.json` and record the latest scorecard (decision accuracy, payable amount MAE/exact match, and clause citation recall) in `TASKS.md` / `README.md`.
3. Verify the Officer Workbench UI works cleanly in a fresh **incognito** browser session (no reliance on local dev cookies or pre-seeded browser state).

---

## 4. Git Discipline

- Commit meaningful milestones daily across all **5 days** of the challenge to maintain a clean, auditable public GitHub commit history.
- Use clear, scoped commit messages (e.g., `feat(soap): add session-refreshing SOAP adapter with retry/backoff`, `feat(rules): implement proportionate deduction and cataract sub-limit`).
- Always check `git status` and `git diff` before committing to ensure no `.env`, secrets, or raw PII dumps are staged.

---

## 5. Policy Quick Reference (`policies/`)

| Feature | Starr Smart Health | Starr Family Floater | Starr Senior Care |
|---|---|---|---|
| **Normal Room Rent Limit** (Cl. 4.1) | 1% of SI / day | INR 6,000 / day | INR 5,000 / day |
| **ICU Room Rent Limit** (Cl. 4.1) | 2% of SI / day | INR 12,000 / day | INR 10,000 / day |
| **Proportionate Deduction** (Cl. 4.2) | Yes (nursing, doctor, surgeon, anaesthetist, OT) | Yes (nursing, doctor, surgeon, anaesthetist, OT) | Yes (nursing, doctor, surgeon, anaesthetist, OT) |
| **Cataract Sub-Limit** (Cl. 4.3) | INR 40,000 / eye (after other deductions) | INR 35,000 / eye (after other deductions) | INR 30,000 / eye (after other deductions) |
| **Co-payment** (Cl. 6.1) | 10% if age >= 61 at admission (after deductions & sub-limits) | None (0%) | 20% on every admissible claim (after deductions & sub-limits) |
| **Initial Waiting Period** (Cl. 3.1) | 30 days (excl. accidents) | 30 days (excl. accidents) | 30 days (excl. accidents) |
| **Specific Waiting Period** (Cl. 3.2) | 24 months (cataract, inguinal hernia, knee replacement, hysterectomy, kidney stones) | 24 months (same 5 conditions) | 24 months (same 5 conditions) |
| **Non-Payables & Exclusions** (Cl. 5.1–5.2) | Admission kit, toiletries, attendant, documentation, gloves, attendant diet, phone, cosmetic; self-inflicted; outside India | Same | Same |
| **Fraud / Tampering** (Cl. 7.4) | Duplicate, altered, or inconsistent documents -> investigate / deny (`query` / `reject`) | Same | Same |
