"""Modular policy configuration registry matching `policies/*.pdf`.

Keeping all numeric limits, sub-limits, waiting periods, and co-pay thresholds
in structured config objects lets mid-week scope changes update rules cleanly
without altering engine logic.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

# M7 Date-versioned rules cutover
V2_EFFECTIVE_DATE = date(2027, 1, 1)
NON_NETWORK_COPAY_RATE = 0.15
MAX_COMBINED_COPAY_RATE = 0.30

DAYCARE_KEYWORDS: tuple[str, ...] = (
    "day care",
    "day-care",
    "daycare",
)


def parse_policy_date(raw: str | None) -> date | None:
    if not raw:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw.strip(), fmt).date()
        except ValueError:
            continue
    return None


def resolve_rules_version(admission_date: str | None) -> str:
    """Resolve rules version by admission_date (`v2` >= 2027-01-01, else `v1`)."""
    admit_dt = parse_policy_date(admission_date)
    if admit_dt is not None and admit_dt >= V2_EFFECTIVE_DATE:
        return "v2"
    return "v1"


def classify_claim_type(
    admission_date: str | None,
    discharge_date: str | None,
    discharge_text: str = "",
    explicit_claim_type: str | None = None,
) -> str:
    """Classify claim_type as `"daycare"` or `"inpatient"` (M7 Change 1)."""
    if explicit_claim_type and explicit_claim_type.strip().lower() in {"daycare", "day-care", "day care"}:
        return "daycare"
    if explicit_claim_type and explicit_claim_type.strip().lower() == "inpatient":
        return "inpatient"

    lower = (discharge_text or "").lower()
    if any(kw in lower for kw in DAYCARE_KEYWORDS):
        return "daycare"

    admit_dt = parse_policy_date(admission_date)
    disch_dt = parse_policy_date(discharge_date)
    if admit_dt is not None and disch_dt is not None and admit_dt == disch_dt:
        return "daycare"

    return "inpatient"

SPECIFIC_WAITING_CONDITIONS: tuple[str, ...] = (
    "cataract",
    "inguinal hernia",
    "knee replacement",
    "hysterectomy",
    "kidney stone",
    "kidney stones",
    "renal calculus",
)

GENERAL_EXCLUSION_KEYWORDS: tuple[str, ...] = (
    "cosmetic surgery",
    "cosmetic treatment",
    "rhinoplasty",
    "liposuction",
    "self-inflicted",
    "self inflicted",
    "intentional self-injury",
    "outside india",
    "abroad",
    "overseas treatment",
)

PROPORTIONATE_CATEGORIES: frozenset[str] = frozenset(
    {"nursing", "doctor_fee", "surgeon_fee", "anaesthetist_fee", "ot_charges"}
)

NON_PROPORTIONATE_CATEGORIES: frozenset[str] = frozenset(
    {"pharmacy", "implants", "consumables", "diagnostics", "other"}
)


@dataclass(frozen=True)
class PolicyConfig:
    """Immutable parameter set for a Starr Health policy wording."""

    plan_name: str
    normal_room_pct_si: float | None = None
    icu_room_pct_si: float | None = None
    normal_room_fixed_inr: float | None = None
    icu_room_fixed_inr: float | None = None
    cataract_sublimit_per_eye: float = 0.0
    copay_rate: float = 0.0
    copay_min_age: int | None = None
    initial_waiting_days: int = 30
    specific_waiting_months: int = 24

    def room_cap_per_day(self, room_type: str, sum_insured: float) -> float:
        is_icu = room_type.lower() == "icu"
        if is_icu:
            if self.icu_room_fixed_inr is not None:
                return self.icu_room_fixed_inr
            return sum_insured * (self.icu_room_pct_si or 0.0)
        if self.normal_room_fixed_inr is not None:
            return self.normal_room_fixed_inr
        return sum_insured * (self.normal_room_pct_si or 0.0)

    def effective_copay_rate(self, age: int) -> float:
        if self.copay_rate <= 0:
            return 0.0
        if self.copay_min_age is not None and age < self.copay_min_age:
            return 0.0
        return self.copay_rate


POLICY_REGISTRY: dict[str, PolicyConfig] = {
    "Starr Smart Health": PolicyConfig(
        plan_name="Starr Smart Health",
        normal_room_pct_si=0.01,
        icu_room_pct_si=0.02,
        cataract_sublimit_per_eye=40000.0,
        copay_rate=0.10,
        copay_min_age=61,
    ),
    "Starr Family Floater": PolicyConfig(
        plan_name="Starr Family Floater",
        normal_room_fixed_inr=6000.0,
        icu_room_fixed_inr=12000.0,
        cataract_sublimit_per_eye=35000.0,
        copay_rate=0.0,
        copay_min_age=None,
    ),
    "Starr Senior Care": PolicyConfig(
        plan_name="Starr Senior Care",
        normal_room_fixed_inr=5000.0,
        icu_room_fixed_inr=10000.0,
        cataract_sublimit_per_eye=30000.0,
        copay_rate=0.20,
        copay_min_age=None,
    ),
}


PLAN_ALIASES: dict[str, str] = {
    "smart": "Starr Smart Health",
    "starr smart health": "Starr Smart Health",
    "family": "Starr Family Floater",
    "family_floater": "Starr Family Floater",
    "starr family floater": "Starr Family Floater",
    "senior": "Starr Senior Care",
    "senior_care": "Starr Senior Care",
    "starr senior care": "Starr Senior Care",
}


def get_policy_config(plan_name: str) -> PolicyConfig:
    """Resolve policy config by canonical plan name or live SOAP code (SMART/FAMILY/SENIOR)."""
    normalized = (plan_name or "").strip().lower()
    canonical = PLAN_ALIASES.get(normalized)
    if canonical and canonical in POLICY_REGISTRY:
        return POLICY_REGISTRY[canonical]
    for name, cfg in POLICY_REGISTRY.items():
        if name.lower() == normalized:
            return cfg
    raise ValueError(f"Unsupported policy plan: {plan_name!r}")
