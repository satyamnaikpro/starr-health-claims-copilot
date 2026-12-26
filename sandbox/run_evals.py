"""Evaluation harness for gold_set_20.json.

Prints a complete claim-by-claim diff comparing predicted vs. expected
decision, payable_amount, and policy_clauses (including missing citations).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.adapters.claims_loader import default_gold_set_path

GOLD_SET_PATH = default_gold_set_path()


def predict_claim(record: dict[str, Any]) -> dict[str, Any]:
    """Predict a claim result.

    Until live OCR outputs for all 20 claim folders are synced locally and
    processed with `OCR_API_KEY`, returns the Phase 0 baseline stub so eval
    scores remain strictly honest (never hardcoding gold answers).
    """
    return {
        "claim_id": record["claim_id"],
        "decision": "query",
        "payable_amount": 0,
        "policy_clauses": [],
        "reason": "Awaiting local claim documents + OCR_API_KEY",
    }


def evaluate(gold_records: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(gold_records)
    decision_matches = 0
    exact_payable_matches = 0
    abs_errors: list[float] = []
    clause_recalls: list[float] = []
    rows: list[dict[str, Any]] = []

    for gold in gold_records:
        pred = predict_claim(gold)

        dec_ok = pred["decision"] == gold["decision"]
        if dec_ok:
            decision_matches += 1

        exp_amt = float(gold.get("payable_amount", 0))
        pred_amt = float(pred.get("payable_amount", 0))
        err = abs(pred_amt - exp_amt)
        abs_errors.append(err)
        if err == 0:
            exact_payable_matches += 1

        exp_clauses = set(gold.get("policy_clauses", []))
        pred_clauses = set(pred.get("policy_clauses", []))
        missing_clauses = sorted(exp_clauses - pred_clauses)
        if exp_clauses:
            clause_recalls.append(len(exp_clauses & pred_clauses) / len(exp_clauses))
        else:
            clause_recalls.append(1.0)

        rows.append(
            {
                "claim_id": gold["claim_id"],
                "expected_decision": gold["decision"],
                "predicted_decision": pred["decision"],
                "expected_payable": exp_amt,
                "predicted_payable": pred_amt,
                "error": err,
                "missing_clauses": missing_clauses,
            }
        )

    return {
        "total": total,
        "decision_accuracy": decision_matches / total if total else 0.0,
        "payable_mae": sum(abs_errors) / total if total else 0.0,
        "exact_payable_matches": exact_payable_matches,
        "clause_citation_recall": sum(clause_recalls) / total if total else 0.0,
        "rows": rows,
    }


def run_m7_eval() -> None:
    """Reproducible before/after evaluation for the 6 M7 test cases."""
    import hashlib

    from src.adapters.soap import MemberProfile
    from src.ingestion.models import BillLineItem, ExtractedClaimData, PageDocument
    from src.rules import evaluate_claim_rules

    cases_path = REPO_ROOT / "sandbox" / "m7_eval_cases.json"
    cases = json.loads(cases_path.read_text(encoding="utf-8"))

    for label, forced_ver in (("BEFORE (v1 only)", "v1"), ("AFTER (date-versioned v1/v2)", None)):
        exact = 0
        errors: list[float] = []
        print("=" * 82)
        print(f"M7 Eval — {label}")
        print("=" * 82)
        for c in cases:
            m = MemberProfile(**c["member"], fetched_at=0.0)
            cl = c["claim"]
            ds = cl.get("discharge_summary", "")
            pages = (
                [
                    PageDocument(
                        page_id=f"{c['case_id']}:ds",
                        source_file="discharge_summary",
                        page_number=1,
                        file_type="text",
                        raw_bytes_hash=hashlib.sha256(ds.encode("utf-8")).hexdigest(),
                        raw_text=ds,
                        doc_type="discharge_summary",
                    )
                ]
                if ds
                else []
            )
            items = [
                BillLineItem(i["description"], i["category"], float(i["amount"]))
                for i in cl["line_items"]
            ]
            ex = ExtractedClaimData(
                claim_id=c["case_id"],
                admission_date=cl["admission_date"],
                discharge_date=cl["discharge_date"],
                diagnosis=cl["diagnosis"],
                room_type=cl["room_type"],
                room_rent_per_day=float(cl["room_rent_per_day"]),
                days=int(cl["days"]),
                network=cl["network"],
                line_items=items,
                computed_line_items_total=sum(i.amount for i in items),
                pages=pages,
            )
            r = evaluate_claim_rules(ex, m, rules_version=forced_ver)
            exp = c["expected"]
            err = abs(r.payable_amount - exp["payable_amount"])
            errors.append(err)
            ok = (
                r.payable_amount == exp["payable_amount"]
                and r.rules_version == exp["rules_version"]
                and r.claim_type == exp["claim_type"]
            )
            if ok:
                exact += 1
            status = "PASS" if ok else "FAIL"
            print(
                f"  [{status}] {c['case_id']}: ver={r.rules_version} type={r.claim_type:<9} "
                f"pay={r.payable_amount:>6.0f} (exp {exp['payable_amount']:>6.0f}) clauses={r.policy_clauses}"
            )
        mae = sum(errors) / len(errors) if errors else 0.0
        print(f"Summary [{label}]: {exact}/{len(cases)} exact | Payable MAE = INR {mae:,.2f}")


def _normalize_field_val(field: str, val: Any) -> str:
    import re

    if val is None:
        return ""
    if field == "total_billed":
        try:
            return str(round(float(val)))
        except (TypeError, ValueError):
            return str(val).strip()
    s = str(val).strip().lower()
    if field == "diagnosis":
        # Strip ICD-10 parenthetical code like "(a90)" or "(h25.9)" for fair matching.
        s = re.sub(r"\s*\([^)]*\)", "", s).strip()
    return re.sub(r"\s+", " ", s)


def run_field_f1_eval() -> dict[str, Any]:
    """G1: Reproducible per-field Precision, Recall, and F1 on gold_set_20.json."""
    from src.adapters.claims_loader import load_claims_index, load_gold_set
    from src.config import AppConfig
    from src.ingestion import GeminiVisionOCRProvider, IngestionQueue

    cfg = AppConfig.from_env()
    entries = {e.claim_id: e for e in load_claims_index(cfg.claims_index_path)}
    gold = load_gold_set(cfg.gold_set_path)
    fields = ("patient_name", "admission_date", "discharge_date", "diagnosis", "total_billed")
    stats = {f: {"tp": 0, "fp": 0, "fn": 0} for f in fields}

    ocr = GeminiVisionOCRProvider(cache_dir=cfg.ocr_cache_dir)
    queue = IngestionQueue(max_workers=2, ocr_provider=ocr)
    processed = 0
    try:
        for g in gold:
            cid = g["claim_id"]
            if cid not in entries:
                continue
            paths = entries[cid].resolved_paths(cfg.claims_dir)
            if not all(p.exists() for p in paths):
                continue
            ex = queue.wait(queue.submit_claim(cid, paths).job_id, timeout=60)
            processed += 1
            pred_map = {
                "patient_name": ex.patient_name,
                "admission_date": ex.admission_date,
                "discharge_date": ex.discharge_date,
                "diagnosis": ex.diagnosis,
                "total_billed": ex.stated_total_billed if ex.stated_total_billed is not None else ex.computed_line_items_total,
            }
            for f in fields:
                exp_n = _normalize_field_val(f, g.get(f))
                pred_n = _normalize_field_val(f, pred_map.get(f))
                if not exp_n and not pred_n:
                    continue
                if f == "diagnosis" and exp_n and pred_n and (exp_n in pred_n or pred_n in exp_n):
                    stats[f]["tp"] += 1
                elif exp_n == pred_n:
                    stats[f]["tp"] += 1
                else:
                    if pred_n:
                        stats[f]["fp"] += 1
                    if exp_n:
                        stats[f]["fn"] += 1
    finally:
        queue.shutdown()

    print("=" * 82)
    print(f"G1 Field-Level Extraction F1 — gold_set_20.json ({processed} claims evaluated)")
    print("=" * 82)
    print(f"{'Field':<18} {'TP':>4} {'FP':>4} {'FN':>4} {'Prec':>8} {'Rec':>8} {'F1':>8}")
    print("-" * 82)
    f1s: list[float] = []
    report: dict[str, Any] = {"claims_evaluated": processed, "fields": {}}
    for f in fields:
        tp, fp, fn = stats[f]["tp"], stats[f]["fp"], stats[f]["fn"]
        prec = tp / (tp + fp) if (tp + fp) else 0.0
        rec = tp / (tp + fn) if (tp + fn) else 0.0
        f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
        f1s.append(f1)
        report["fields"][f] = {"tp": tp, "fp": fp, "fn": fn, "precision": round(prec, 4), "recall": round(rec, 4), "f1": round(f1, 4)}
        print(f"{f:<18} {tp:>4} {fp:>4} {fn:>4} {prec:>7.1%} {rec:>7.1%} {f1:>7.1%}")
    macro_f1 = sum(f1s) / len(f1s) if f1s else 0.0
    report["macro_f1"] = round(macro_f1, 4)
    print("-" * 82)
    print(f"{'Macro-Avg F1':<18} {'':>14} {'':>8} {'':>8} {macro_f1:>7.1%}")
    print("=" * 82)
    return report


def main() -> None:
    if "--m7" in sys.argv:
        run_m7_eval()
        return
    if "--fields" in sys.argv:
        run_field_f1_eval()
        return

    if not GOLD_SET_PATH.exists():
        raise FileNotFoundError(f"Missing {GOLD_SET_PATH}")

    gold_records = json.loads(GOLD_SET_PATH.read_text(encoding="utf-8"))
    report = evaluate(gold_records)

    print("=" * 82)
    print("Starr Health Claims Copilot — gold_set_20.json Full Audit Scorecard")
    print("=" * 82)
    print(f"Claims Evaluated       : {report['total']}")
    print(f"Decision Accuracy      : {report['decision_accuracy']:.1%}")
    print(f"Payable Amount MAE     : INR {report['payable_mae']:,.2f}")
    print(f"Exact Payable Matches  : {report['exact_payable_matches']} / {report['total']}")
    print(f"Clause Citation Recall : {report['clause_citation_recall']:.1%}")
    print("-" * 82)
    print(f"{'Claim':<8} {'ExpDec':<8} {'PredDec':<8} {'ExpPay':>9} {'PredPay':>9} {'Diff':>9}  Missing Clauses")
    print("-" * 82)
    for r in report["rows"]:
        miss = ",".join(r["missing_clauses"]) if r["missing_clauses"] else "-"
        print(
            f"{r['claim_id']:<8} {r['expected_decision']:<8} {r['predicted_decision']:<8} "
            f"{r['expected_payable']:>9.0f} {r['predicted_payable']:>9.0f} {r['error']:>9.0f}  {miss}"
        )
    print("=" * 82)


if __name__ == "__main__":
    main()
