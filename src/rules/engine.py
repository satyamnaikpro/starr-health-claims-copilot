"""Deterministic Policy Rules Engine for Starr Health Claims Copilot.

ALL financial arithmetic lives here — zero LLM math (per AGENTS.md Section 2.1).
Every evaluation emits exact policy clause citations and an auditable calculation trace.
"""

from __future__ import annotations

import calendar
from datetime import date, datetime

from src.adapters.soap.models import MemberProfile
from src.ingestion.models import ExtractedClaimData
from src.rules.models import CalculationStep, RuleEvaluation
from src.rules.policies import (
    GENERAL_EXCLUSION_KEYWORDS,
    MAX_COMBINED_COPAY_RATE,
    NON_NETWORK_COPAY_RATE,
    NON_PROPORTIONATE_CATEGORIES,
    PROPORTIONATE_CATEGORIES,
    SPECIFIC_WAITING_CONDITIONS,
    classify_claim_type,
    get_policy_config,
    resolve_rules_version,
)


def _parse_iso_date(raw: str | None) -> date | None:
    if not raw:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw.strip(), fmt).date()
        except ValueError:
            continue
    return None


def _add_months(d: date, months: int) -> date:
    """Add exact calendar months (clamping day to end of month)."""
    month_idx = (d.month - 1) + months
    year = d.year + month_idx // 12
    month = (month_idx % 12) + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(d.day, last_day))


def _months_between(start: date, end: date) -> float:
    return (end - start).days / 30.4375


def _is_cataract(diagnosis: str | None) -> bool:
    return "cataract" in (diagnosis or "").lower()


def _matches_specific_waiting(diagnosis: str | None) -> str | None:
    lower = (diagnosis or "").lower()
    for condition in SPECIFIC_WAITING_CONDITIONS:
        if condition in lower:
            return condition
    return None


def _matches_general_exclusion(diagnosis: str | None, extra_text: str = "") -> str | None:
    haystack = f"{diagnosis or ''} {extra_text}".lower()
    for kw in GENERAL_EXCLUSION_KEYWORDS:
        if kw in haystack:
            return kw
    return None


def evaluate_claim_rules(
    claim: ExtractedClaimData,
    member: MemberProfile,
    cataract_eyes: int = 1,
    rules_version: str | None = None,
) -> RuleEvaluation:
    """Apply Starr Health policy rules deterministically to an extracted claim.

    Rule versioning (M7):
    - `v1` (admission_date < 2027-01-01 or missing): existing rules unchanged.
    - `v2` (admission_date >= 2027-01-01): enables day-care Cl. 4.1/4.2 bypass
      and non-network 15% co-pay (30% combined cap).
    """
    cfg = get_policy_config(member.plan_name)
    resolved_version = rules_version or resolve_rules_version(claim.admission_date)

    # Combine OCR page text for exclusion screening (Cl. 5.2) & day-care detection.
    page_text = " ".join(p.raw_text for p in claim.pages if not p.is_duplicate)
    claim_type = classify_claim_type(
        admission_date=claim.admission_date,
        discharge_date=claim.discharge_date,
        discharge_text=page_text,
        explicit_claim_type=claim.claim_type,
    )

    total_billed = round(
        claim.computed_line_items_total
        if claim.computed_line_items_total > 0
        else (claim.stated_total_billed or 0.0),
        2,
    )

    result = RuleEvaluation(
        claim_id=claim.claim_id,
        plan_name=cfg.plan_name,
        decision="approve",
        total_billed=total_billed,
        payable_amount=0.0,
        rules_version=resolved_version,
        claim_type=claim_type,
        network=claim.network,
    )
    clauses: set[str] = set()

    # Clause 5.2: General exclusions.
    exclusion = _matches_general_exclusion(claim.diagnosis, page_text)
    if exclusion:
        clauses.add("5.2")
        result.excluded = True
        result.decision = "reject"
        result.payable_amount = 0.0
        result.policy_clauses = sorted(clauses)
        result.reasons.append(f"Excluded treatment ({exclusion}) (clause 5.2)")
        result.calculation_trace.append(
            CalculationStep("5.2", "General Exclusion", total_billed, total_billed, 0.0, exclusion)
        )
        return result

    # Waiting periods (Clauses 3.1 & 3.2).
    start_dt = _parse_iso_date(member.first_policy_start_date)
    admit_dt = _parse_iso_date(claim.admission_date)
    if start_dt and admit_dt:
        days_covered = (admit_dt - start_dt).days
        if not claim.is_accident and days_covered < cfg.initial_waiting_days:
            clauses.add("3.1")
            result.waiting_period_ok = False
            result.decision = "reject"
            result.payable_amount = 0.0
            result.policy_clauses = sorted(clauses)
            result.reasons.append(
                f"Initial {cfg.initial_waiting_days}-day waiting period not completed ({days_covered} days) (clause 3.1)"
            )
            result.calculation_trace.append(
                CalculationStep("3.1", "Initial Waiting Period", total_billed, total_billed, 0.0, f"{days_covered}d < {cfg.initial_waiting_days}d")
            )
            return result

        spec_cond = _matches_specific_waiting(claim.diagnosis)
        if spec_cond and _add_months(start_dt, cfg.specific_waiting_months) > admit_dt:
            months_covered = int(_months_between(start_dt, admit_dt))
            clauses.add("3.2")
            result.waiting_period_ok = False
            result.decision = "reject"
            result.payable_amount = 0.0
            result.policy_clauses = sorted(clauses)
            result.reasons.append(
                f"Specific {cfg.specific_waiting_months}-month waiting period for {spec_cond} not completed ({months_covered} months) (clause 3.2)"
            )
            result.calculation_trace.append(
                CalculationStep("3.2", "Specific Waiting Period", total_billed, total_billed, 0.0, f"{months_covered}m < {cfg.specific_waiting_months}m")
            )
            return result

    # Bucket line items by rule category.
    room_billed = 0.0
    prop_billed = 0.0
    non_prop_billed = 0.0
    non_payable_billed = 0.0
    has_icu_item = claim.room_type.lower() == "icu"

    for item in claim.line_items:
        if item.category == "non_payable":
            non_payable_billed += item.amount
        elif item.category == "icu_rent":
            room_billed += item.amount
            has_icu_item = True
        elif item.category == "room_rent":
            room_billed += item.amount
        elif item.category in PROPORTIONATE_CATEGORIES:
            prop_billed += item.amount
        elif item.category in NON_PROPORTIONATE_CATEGORIES:
            non_prop_billed += item.amount
        else:
            non_prop_billed += item.amount

    running = room_billed + prop_billed + non_prop_billed + non_payable_billed
    if running == 0.0 and total_billed > 0.0:
        # Fallback if OCR extracted only a lump-sum total with no itemized lines.
        running = total_billed
        non_prop_billed = total_billed

    # Clause 5.1: Non-payable items.
    if non_payable_billed > 0:
        clauses.add("5.1")
        before = running
        running -= non_payable_billed
        result.non_payable_deduction = round(non_payable_billed, 2)
        result.calculation_trace.append(
            CalculationStep("5.1", "Non-Payable Items", round(before, 2), round(non_payable_billed, 2), round(running, 2))
        )

    # Clauses 4.1 & 4.2: Room rent cap & proportionate deduction.
    # M7 Change 1: For v2 daycare claims, bypass Clauses 4.1 and 4.2.
    bypass_room_caps = resolved_version == "v2" and claim_type == "daycare"
    room_type = "icu" if has_icu_item else "normal"
    cap_per_day = cfg.room_cap_per_day(room_type, member.sum_insured)
    days = claim.days if (claim.days and claim.days > 0) else 1

    actual_rent_per_day: float | None = claim.room_rent_per_day
    if actual_rent_per_day is None and room_billed > 0:
        actual_rent_per_day = room_billed / days

    if bypass_room_caps:
        result.reasons.append("Day-care claim (claim_type=daycare): room rent cap & proportionate deduction bypassed (rules v2)")
        result.calculation_trace.append(
            CalculationStep("4.1/4.2", "Day-care Bypass (v2)", round(running, 2), 0.0, round(running, 2), "Room rent cap & proportionate deduction bypassed")
        )
    elif actual_rent_per_day is not None and cap_per_day > 0 and actual_rent_per_day > cap_per_day:
        ratio = cap_per_day / actual_rent_per_day
        result.proportionate_ratio = round(ratio, 6)
        clauses.update({"4.1", "4.2"})

        room_cap_total = cap_per_day * days
        room_deduction = max(0.0, room_billed - room_cap_total) if room_billed > 0 else 0.0
        if room_deduction > 0:
            before = running
            running -= room_deduction
            result.room_rent_deduction = round(room_deduction, 2)
            result.calculation_trace.append(
                CalculationStep(
                    "4.1",
                    f"{room_type.upper()} Room Rent Cap (INR {cap_per_day:,.0f}/day)",
                    round(before, 2),
                    round(room_deduction, 2),
                    round(running, 2),
                    f"Actual INR {actual_rent_per_day:,.0f}/day x {days}d",
                )
            )

        prop_deduction = max(0.0, prop_billed * (1.0 - ratio))
        if prop_deduction > 0:
            before = running
            running -= prop_deduction
            result.proportionate_deduction = round(prop_deduction, 2)
            result.calculation_trace.append(
                CalculationStep(
                    "4.2",
                    "Proportionate Deduction",
                    round(before, 2),
                    round(prop_deduction, 2),
                    round(running, 2),
                    f"Ratio {ratio:.4f} applied to nursing/doctor/surgeon/anaesthetist/OT",
                )
            )
            result.reasons.append(
                f"Proportionate deduction at {ratio:.1%} applied (clauses 4.1, 4.2)"
            )

    # Clause 4.3: Cataract sub-limit (applied AFTER other deductions).
    if _is_cataract(claim.diagnosis) and cfg.cataract_sublimit_per_eye > 0:
        cap = cfg.cataract_sublimit_per_eye * max(1, cataract_eyes)
        if running > cap:
            clauses.add("4.3")
            deduction = running - cap
            before = running
            running = cap
            result.cataract_deduction = round(deduction, 2)
            result.calculation_trace.append(
                CalculationStep(
                    "4.3",
                    f"Cataract Sub-Limit (INR {cap:,.0f})",
                    round(before, 2),
                    round(deduction, 2),
                    round(running, 2),
                )
            )
            result.reasons.append(f"Cataract sub-limit INR {cap:,.0f} (clause 4.3)")

    # Clause 6.1 (+ M7 Change 2 non-network co-pay for v2): Co-payment AFTER deductions & sub-limits.
    plan_copay_rate = cfg.effective_copay_rate(member.age)
    non_network_rate = NON_NETWORK_COPAY_RATE if (resolved_version == "v2" and claim.network is False) else 0.0
    combined_copay_rate = min(MAX_COMBINED_COPAY_RATE, plan_copay_rate + non_network_rate)
    result.non_network_copay_rate = non_network_rate
    result.combined_copay_rate = combined_copay_rate

    if combined_copay_rate > 0 and running > 0:
        clauses.add("6.1")
        deduction = running * combined_copay_rate
        before = running
        running -= deduction
        result.copay_deduction = round(deduction, 2)
        pct = int(round(combined_copay_rate * 100))
        if non_network_rate > 0:
            raw_pct = int(round((plan_copay_rate + non_network_rate) * 100))
            cap_note = f" (capped from {raw_pct}% to 30%)" if (plan_copay_rate + non_network_rate) > MAX_COMBINED_COPAY_RATE else ""
            label = f"Combined Co-payment ({pct}%: plan + 15% non-network){cap_note}"
            reason = f"Combined co-pay {pct}% incl. 15% non-network{cap_note} (clause 6.1)"
        else:
            label = f"Co-payment ({pct}%)"
            reason = f"Co-pay {pct}% (clause 6.1)"
        result.calculation_trace.append(
            CalculationStep("6.1", label, round(before, 2), round(deduction, 2), round(running, 2))
        )
        result.reasons.append(reason)

    # Clause 1.3: Sum insured ceiling.
    if member.sum_insured > 0 and running > member.sum_insured:
        clauses.add("1.3")
        deduction = running - member.sum_insured
        before = running
        running = member.sum_insured
        result.calculation_trace.append(
            CalculationStep("1.3", "Sum Insured Cap", round(before, 2), round(deduction, 2), round(running, 2))
        )
        result.reasons.append(f"Capped at sum insured INR {member.sum_insured:,.0f} (clause 1.3)")

    result.payable_amount = round(max(0.0, running))
    result.policy_clauses = sorted(clauses)

    # Determine final deterministic decision.
    has_policy_limit_deduction = (
        result.room_rent_deduction > 0
        or result.proportionate_deduction > 0
        or result.cataract_deduction > 0
        or result.copay_deduction > 0
    )
    non_payable_ratio = (
        (result.non_payable_deduction / total_billed) if total_billed > 0 else 0.0
    )
    if result.payable_amount <= 0:
        result.decision = "reject"
    elif has_policy_limit_deduction or non_payable_ratio > 0.05:
        result.decision = "partial"
    else:
        result.decision = "approve"

    if not result.reasons:
        result.reasons.append("Payable as per policy")

    return result


REQUIRED_DOC_TYPES: tuple[str, ...] = (
    "final_bill",
    "discharge_summary",
    "prescription",
    "lab_report",
    "member_id",
)


def check_required_documents(claim: ExtractedClaimData) -> list[str]:
    """Return missing document types per Clause 7.1."""
    found = set(claim.document_types_found)
    return [doc for doc in REQUIRED_DOC_TYPES if doc not in found]
