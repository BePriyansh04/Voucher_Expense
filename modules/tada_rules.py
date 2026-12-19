"""Desire Energy TA/DA Policy (SOP DESPL/SOP/HR/168/00, rev. 23-May-2024) as rules.

Everything a tour-voucher check needs from the policy lives here: lodging and
DA caps by designation and city category, travel class entitlement, personal
vehicle rates, local auto limits and the Annexure 1 city list. The values are
written to master/TADA_Rules_Master.xlsx on first use and read back from it,
so Accounts can update a rate without a code change.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill

POLICY_VERSION = "TADA DESPL/SOP/HR/168/00 rev 23-May-2024 + tour check points"

# --------------------------------------------------------------------------
# Designation bands. Order matters: the first pattern that matches wins, so the
# specific titles ("assistant general manager") come before the general ones
# ("general manager", "manager").
# --------------------------------------------------------------------------
BAND_PATTERNS: list[tuple[str, str]] = [
    ("director", r"\b(director|president|vice president|vp|coo|ceo|cfo|cto|md)\b"),
    ("dgm_agm", r"\b(deputy general manager|dy general manager|dgm|assistant general manager|asst general manager|agm)\b"),
    ("gm", r"\b(senior general manager|sr general manager|general manager|sr gm|gm)\b"),
    ("sr_manager", r"\b(senior manager|sr manager)\b"),
    ("dy_asst_manager", r"\b(deputy manager|dy manager|assistant manager|asst manager|asst mgr)\b"),
    ("manager", r"\b(manager|bdm|business development manager)\b"),
    ("executive", r"\b(senior executive|sr executive|executive)\b"),
    ("worker", r"\b(worker|driver|peon|helper|blue collar|operator|fitter|electrician|plumber|labour|labor|khalasi|office boy)\b"),
]

BAND_LABELS: dict[str, str] = {
    "director": "Director, President & VP",
    "gm": "Sr. GM & GM",
    "dgm_agm": "DGM & AGM",
    "sr_manager": "Sr. Manager",
    "manager": "Manager & BDM",
    "dy_asst_manager": "Dy. Manager & Asst. Manager",
    "executive": "Sr. Executive & Executive",
    "worker": "All Workers, Drivers, Peons",
}

# Section 6a: lodging (excl. GST) and DA per day, by city category. None = actuals.
DEFAULT_LODGING: dict[str, dict[str, float | None]] = {
    "director": {"A": None, "B": None, "C": None},
    "gm": {"A": None, "B": None, "C": None},
    "dgm_agm": {"A": 5000, "B": 4000, "C": 3500},
    "sr_manager": {"A": 3500, "B": 3000, "C": 2800},
    "manager": {"A": 3500, "B": 3000, "C": 2800},
    "dy_asst_manager": {"A": 1500, "B": 1200, "C": 1000},
    "executive": {"A": 1200, "B": 1100, "C": 1000},
    "worker": {"A": 1000, "B": 1000, "C": 1000},
}
DEFAULT_DA: dict[str, dict[str, float | None]] = {
    "director": {"A": None, "B": None, "C": None},
    "gm": {"A": None, "B": None, "C": None},
    "dgm_agm": {"A": 1000, "B": 850, "C": 800},
    "sr_manager": {"A": 550, "B": 450, "C": 400},
    "manager": {"A": 550, "B": 450, "C": 400},
    "dy_asst_manager": {"A": 550, "B": 450, "C": 400},
    "executive": {"A": 450, "B": 400, "C": 350},
    "worker": {"A": 350, "B": 300, "C": 300},
}

# Section 5iii: highest travel class each band may book.
#   air   > ac12 (1st/2nd AC) > ac3 (3rd AC / AC bus) > basic (non-AC bus/train)
TRAVEL_CLASS_RANK = {"basic": 0, "ac3": 1, "ac12": 2, "air": 3}
DEFAULT_MAX_CLASS: dict[str, str] = {
    "director": "air",
    "gm": "air",
    "dgm_agm": "ac12",
    "sr_manager": "ac12",
    "manager": "ac3",
    "dy_asst_manager": "ac3",
    "executive": "ac3",
    "worker": "basic",
}

# Annexure 1. Every city not listed in A or B is category C.
CITY_A = ["Mumbai", "Delhi", "Gurugram", "Gurgaon", "Hyderabad", "New Delhi", "Noida", "Greater Noida",
          "West Delhi", "Kolkata", "Ahmedabad", "Bangalore", "Bengaluru", "Chennai"]
CITY_B = ["Kanpur", "Lucknow", "Nagpur", "Nashik", "Patna", "Kochi", "Surat", "Pune", "Vishakhapatnam",
          "Visakhapatnam", "Vijayawada", "Vijay Vada", "Bhopal", "Vadodara", "Ludhiana", "Agra", "Madurai",
          "Coimbatore", "Faridabad", "Varanasi", "Rajkot", "Jabalpur", "Jamshedpur", "Allahabad", "Prayagraj",
          "Amritsar", "Indore", "Jodhpur", "Jaisalmer", "Kota", "Udaipur", "Jaipur"]

DEFAULT_SETTINGS: dict[str, float] = {
    "two_wheeler_rate_per_km": 3.35,      # 5i Motorcycle/Scooter
    "four_wheeler_rate_per_km": 10.0,     # 5i Any four wheeler
    "auto_cash_voucher_max": 200.0,       # 5iv up to Rs 200 via cash voucher
    "auto_upi_max": 500.0,                # 5iv Rs 200-500 needs UPI; above not allowed
    "lodging_gst_allowance_pct": 12.0,    # 6a caps exclude GST (hotel GST 12% <= Rs 7,500)
    "full_day_min_hours": 24.0,           # 6: < 24 h -> half DA, no lodging
    "claim_within_days": 7.0,             # 6b fill voucher within 7 days
    "amount_tolerance": 1.0,              # rounding
    # Tour check points. These sit on top of the policy above, which is why
    # they are separate settings rather than edits to the ones above: the
    # policy's own 5iv limits still describe a remote-location auto, and these
    # describe the cases the check points add.
    "online_cab_max": 500.0,              # check point 3: cab or bike booked online
    "site_auto_max": 500.0,               # check point 4: auto to site, as approved
    "monthly_auto_max": 1000.0,           # check point 5: auto charged monthly
}

# --------------------------------------------------------------------------
# What each tour cost line must be supported by (TADA 5, 6b). Used for check G
# and for Gemini's requirement ticks. "Payment proof is mandatory in all cases".
# --------------------------------------------------------------------------
TOUR_GROUP = "Tour Expense"
TOUR_REQUIREMENTS: list[tuple[str, str, bool, bool, bool, str, bool]] = [
    # (subgroup, required documents, mandatory, payment proof req, bill req, instructions, any one of)
    ("Personal Vehicle (per km)", "Prior written HOD approval for personal vehicle", True, False, False,
     "TADA 5i: reimbursed per km (two-wheeler Rs 3.35, four-wheeler Rs 10); claim without prior HOD approval is rejected. "
     "Toll is covered. Check point 12: where the employee claims DA instead on a personal-vehicle voucher, the DA line "
     "needs no supporting document.", False),
    ("Company / Rental Vehicle", "Petrol slip / UPI", True, False, False,
     "TADA 5ii: users of company or rental vehicles are not eligible for TA. Check point 11: travelling on a company "
     "vehicle is approved on a petrol slip or UPI. Check point 1: food claimed on such a tour is approved on a cash "
     "voucher, calculated day wise.", True),
    ("Public Transport Fare", "Ticket / UPI", True, False, False,
     "TADA 5iii: class as per designation. Check point 7: a bus or train journey, as approved, is settled by the ticket "
     "or by UPI - either one, not both. Check point 3: a cab or bike booked online is approved on a cash voucher, UPI or "
     "the booking invoice, up to Rs 500.", True),
    ("Local Auto Charges (up to Rs 200)", "Cash voucher / UPI", True, False, False,
     "TADA 5iv: auto in remote locations. Check point 4: an auto to site, as approved, is settled by a cash voucher or "
     "UPI up to Rs 500 - the policy's Rs 200 cash-voucher ceiling does not apply to it.", True),
    ("Local Auto Charges (Rs 200-500)", "Cash voucher / UPI", True, False, False,
     "TADA 5iv with check point 4: a cash voucher is accepted up to Rs 500, not only UPI. Check point 5: auto charged "
     "monthly is approved on a cash voucher up to Rs 1,000 for the month.", True),
    ("Lodging", "Hotel invoice + Payment Proof", True, True, True,
     "TADA 6: lodging only for tours over 24 hours; cap by designation and city (excl. GST).", False),
    ("Daily Allowance", "", False, False, False,
     "TADA 6a: DA per day by designation and city; half DA for tours under 24 hours. Check point 12: DA needs no "
     "supporting document. Check point 2: where several days of food are claimed within DA, a cash voucher covering "
     "those days is what approves it.", False),
    ("Food Expenses", "Cash voucher / Food bill", True, False, False,
     "TADA 6a: no meal expenses over and above the DA. Check point 1: food on a company-vehicle tour is approved on a "
     "cash voucher with the amount calculated day wise.", True),
    ("Other Expenses", "Toll statement / UPI", True, False, False,
     "TADA 5i: toll is covered for personal vehicles. Check point 8: other expenses during a tour are approved on a "
     "toll statement or UPI.", True),

]


@dataclass
class VehicleRateRule:
    """City-to-city maximum fare / distance rule by vehicle type from TADA_Rules_Master."""

    from_city: str
    to_city: str
    vehicle_type: str
    distance_km: float | None = None
    rate_per_km: float | None = None
    max_allowed_amount: float | None = None
    bidirectional: bool = True
    notes: str = ""

    def allowed_amount(self, tada: "TADARules") -> float | None:
        if self.max_allowed_amount is not None and self.max_allowed_amount > 0:
            return round(float(self.max_allowed_amount), 2)
        if self.distance_km is not None and self.distance_km > 0:
            if self.rate_per_km is not None and self.rate_per_km > 0:
                return round(float(self.distance_km) * float(self.rate_per_km), 2)
            v = (self.vehicle_type or "").lower()
            if re.search(r"bike|scooter|motor ?cycle|two ?wheeler|2 ?wheeler|\b2w\b", v):
                return round(float(self.distance_km) * tada.s("two_wheeler_rate_per_km"), 2)
            if re.search(r"car|four ?wheeler|4 ?wheeler|jeep|suv|\b4w\b", v):
                return round(float(self.distance_km) * tada.s("four_wheeler_rate_per_km"), 2)
        return None


@dataclass
class TADARules:
    lodging: dict[str, dict[str, float | None]] = field(default_factory=lambda: {k: dict(v) for k, v in DEFAULT_LODGING.items()})
    da: dict[str, dict[str, float | None]] = field(default_factory=lambda: {k: dict(v) for k, v in DEFAULT_DA.items()})
    max_class: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_MAX_CLASS))
    city_category: dict[str, str] = field(default_factory=dict)
    settings: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_SETTINGS))
    vehicle_rates: list[VehicleRateRule] = field(default_factory=list)
    version: str = POLICY_VERSION

    def __post_init__(self) -> None:
        if not self.city_category:
            self.city_category = {c.lower(): "A" for c in CITY_A} | {c.lower(): "B" for c in CITY_B}

    def s(self, key: str) -> float:
        return float(self.settings.get(key, DEFAULT_SETTINGS[key]))


def designation_band(designation: str | None) -> str | None:
    """Map an iERP designation ("Assistant Manager", "Sr. Executive") to a TADA band."""
    text = re.sub(r"[^a-z ]+", " ", (designation or "").lower())
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return None
    for band, pattern in BAND_PATTERNS:
        if re.search(pattern, text):
            return band
    return None


def travel_class(traveling_by: str | None) -> str | None:
    """Classify free-text 'Traveling By' into a TADA travel class; None if not a ticketed mode."""
    t = (traveling_by or "").lower()
    if not t.strip():
        return None
    if re.search(r"\b(flight|air|aeroplane|airplane|plane|indigo|air india|spicejet|vistara|akasa)\b", t):
        return "air"
    if re.search(r"\b(1a|2a|1st ac|2nd ac|first ac|second ac|ac first|ac 2 tier|ac 1 tier|2 tier|1 tier|ii ac|i ac|ec|executive chair)\b", t):
        return "ac12"
    if re.search(r"\b(3a|3ac|3e|3rd ac|third ac|ac 3 tier|3 tier|iii ac|ac bus|volvo|ac sleeper bus|ac chair|cc|chair car)\b", t):
        return "ac3"
    if re.search(r"\b(bus|train|sleeper|sl|general|2s|rail|railway)\b", t):
        return "basic"
    return None


def is_local_cab(traveling_by: str | None) -> bool:
    return bool(re.search(r"\b(cab|taxi|uber|ola|rapido|meru)\b", (traveling_by or "").lower()))


def _norm_token(text: str | None) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower())).strip()


def _vehicle_canonical(text: str | None) -> str:
    t = _norm_token(text)
    if not t:
        return ""
    if re.search(r"\b(bike|scooter|scooty|motor ?cycle|two ?wheeler|2 ?wheeler|2w)\b", t):
        return "two_wheeler"
    if re.search(r"\b(car|four ?wheeler|4 ?wheeler|4w|jeep|suv)\b", t):
        return "four_wheeler"
    cls = travel_class(text)
    return cls or ""


def _place_match_score(place_norm: str, city_norm: str) -> int:
    if not place_norm or not city_norm:
        return 0
    if place_norm == city_norm:
        return 2
    if f" {city_norm} " in f" {place_norm} " or f" {place_norm} " in f" {city_norm} ":
        return 1
    return 0


def _vehicle_match_score(traveling_by: str, rule_vehicle: str) -> int:
    trav = _norm_token(traveling_by)
    rule_v = _norm_token(rule_vehicle)
    if not trav or not rule_v:
        return 0
    if trav == rule_v:
        return 3
    if f" {rule_v} " in f" {trav} " or f" {trav} " in f" {rule_v} ":
        return 2
    c1, c2 = _vehicle_canonical(trav), _vehicle_canonical(rule_v)
    if c1 and c1 == c2:
        return 1
    return 0


def lookup_vehicle_rate(
    from_place: str | None,
    to_place: str | None,
    traveling_by: str | None,
    rules: TADARules | None,
) -> tuple[VehicleRateRule | None, float | None]:
    """Find the best matching city-to-city vehicle rate in TADARules.vehicle_rates."""
    if rules is None or not rules.vehicle_rates:
        return None, None
    f_norm = _norm_token(from_place)
    t_norm = _norm_token(to_place)
    if not f_norm or not t_norm or not _norm_token(traveling_by):
        return None, None

    best_key: tuple[int, int, int] | None = None
    best_pair: tuple[VehicleRateRule, float] | None = None

    for rule in rules.vehicle_rates:
        allowed = rule.allowed_amount(rules)
        if allowed is None:
            continue
        v_score = _vehicle_match_score(traveling_by or "", rule.vehicle_type)
        if v_score <= 0:
            continue

        rf, rt = _norm_token(rule.from_city), _norm_token(rule.to_city)
        p_scores: list[int] = []
        s1, s2 = _place_match_score(f_norm, rf), _place_match_score(t_norm, rt)
        if s1 > 0 and s2 > 0:
            p_scores.append(s1 + s2)
        if rule.bidirectional:
            r1, r2 = _place_match_score(f_norm, rt), _place_match_score(t_norm, rf)
            if r1 > 0 and r2 > 0:
                p_scores.append(r1 + r2)
        if not p_scores:
            continue

        rank = (v_score, max(p_scores), len(rf) + len(rt))
        if best_key is None or rank > best_key:
            best_key = rank
            best_pair = (rule, allowed)

    return best_pair if best_pair is not None else (None, None)


def city_category_of(place: str | None, rules: TADARules) -> str | None:
    """Category of a city named in a free-text place, if it is an Annexure A/B city."""
    text = f" {re.sub(r'[^a-z ]+', ' ', (place or '').lower())} "
    found = None
    for city, cat in rules.city_category.items():
        if f" {city} " in text:
            if found is None or cat < found:  # prefer the higher category (A < B)
                found = cat
    return found


# --------------------------------------------------------------------------
# Voucher Category (iERP list column: Manual / DPMS / O&M)
# --------------------------------------------------------------------------
# What it changes: DPMS and O&M tours are raised by a system that already knows
# the route, so the claim is paid on distance at the policy rate and there is
# nothing for the employee to attach. Asking for a bill there would flag every
# such voucher as missing a document that is not supposed to exist.
#
# Manual tours are entered by hand and do need backing - but only when the
# travel actually left the home city. A run inside Jaipur has no ticket to
# show; a trip to another city does.

SYSTEM_RAISED_CATEGORIES = {"dpms", "o&m", "om", "o & m", "o and m"}

# The only travel excused from a ticket is a public-vehicle run inside Jaipur.
HOME_CITY = "jaipur"

# Words that name a part of a place rather than the place itself. "Jaipur HO"
# and "Jaipur Local" are both Jaipur, and employees type whichever they please.
PLACE_NOISE = {"local", "ho", "h", "o", "office", "city", "site", "plant", "depot",
               "ro", "head", "branch", "dist", "district", "town", "area", "project"}

# Someone writing a whole route into one box - "Weir to Bayana" - has named two
# places, not one. Real vouchers do this, and reading it as a single city would
# waive the ticket for a journey that plainly left town.
_ROUTE_MARKER = re.compile(r"\b(to|se|se\s+)\b|->|-->|→|\bvia\b", re.I)


def normalize_category(raw: str | None) -> str:
    """"O & M", "O&M", "o and m" -> "o&m". Blank stays blank."""
    text = re.sub(r"\s+", "", (raw or "").strip().lower())
    return "o&m" if text in {"o&m", "om", "oandm"} else text


def is_system_raised(category: str | None) -> bool:
    """DPMS and O&M vouchers are raised from system data, not typed by hand."""
    return normalize_category(category) in {"dpms", "o&m"}


def place_tokens(place: str | None) -> list[str]:
    """"Jaipur H.O." -> ["jaipur"]. Noise words and punctuation go; order stays."""
    text = re.sub(r"[^a-z0-9]+", " ", (place or "").strip().lower())
    return [t for t in text.split() if t and t not in PLACE_NOISE]


def names_a_route(place: str | None) -> bool:
    """True when one box holds a journey rather than a place."""
    return bool(_ROUTE_MARKER.search(place or ""))


def is_local_journey(from_place: str | None, to_place: str | None) -> bool:
    """Both ends inside Jaipur.

    Matching is on the leading place word, so "Jaipur HO" to "Jaipur Sitapura"
    is local - Sitapura is part of Jaipur, and a locality name should not force
    a ticket that does not exist.

    Two things are deliberately not local: a blank end, because an unknown
    place must not quietly waive a document, and a box that names a route, as
    real vouchers write "Weir to Bayana" into the destination.
    """
    if names_a_route(from_place) or names_a_route(to_place):
        return False
    a, b = place_tokens(from_place), place_tokens(to_place)
    if not a or not b:
        return False
    return a[0] == b[0] == HOME_CITY


def is_public_vehicle(voucher_type: str | None) -> bool:
    """Only a public-vehicle claim has a ticket to be excused from. A personal
    or company vehicle is judged on its own terms."""
    return "public" in (voucher_type or "").strip().lower()


def supporting_waiver(category: str | None, from_place: str | None,
                      to_place: str | None, voucher_type: str | None = None) -> tuple[bool, str]:
    """Should this tour line be excused from supporting documents?

    Returns (waived, reason). The reason is written into the report so a
    reviewer can see why nothing was demanded, rather than finding a silent gap.
    """
    cat = normalize_category(category)
    if cat in {"dpms", "o&m"}:
        label = "DPMS" if cat == "dpms" else "O&M"
        return True, (
            f"Voucher Category {label}: raised from system data and paid on distance "
            "at the TA/DA rate, so no supporting document is expected."
        )
    if (cat == "manual" and is_public_vehicle(voucher_type)
            and is_local_journey(from_place, to_place)):
        return True, (
            f"Voucher Category Manual, public vehicle within {HOME_CITY.title()} "
            f"({from_place} to {to_place}): a local run has no ticket to attach."
        )
    return False, ""


def register_tour_rules(rules: Any, tada: TADARules) -> None:
    """Teach the cash-voucher rule set about tour components (checks C, D, G) and
    attach the TA/DA limits (check I). Payment proof is mandatory in all tour
    cases (TADA 6b), so the cash-voucher exemptions (sealed invoice <= Rs 5,000,
    self-declaration <= Rs 500) are switched off for these lines."""
    from modules.master_rules import SupportingRequirement, normalize_label

    g = normalize_label(TOUR_GROUP)
    rules.allowed_groups.add(g)
    for sub, docs, mandatory, pay, bill, notes, any_one in TOUR_REQUIREMENTS:
        s = normalize_label(sub)
        rules.allowed_mappings[(g, s)] = True
        rules.supporting_requirements[(g, s)] = SupportingRequirement(
            expense_group=TOUR_GROUP, expense_subgroup=sub, required_document_type=docs,
            mandatory=mandatory, payment_proof_required=pay, bill_required=bill,
            additional_instructions=notes, no_exemptions=True, any_one_of=any_one,
        )
    rules.tada = tada


# --------------------------------------------------------------------------
# Workbook
# --------------------------------------------------------------------------

def _style(ws: Any, headers: list[str], rows: list[list[Any]]) -> None:
    fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    ws.append(headers)
    for c in ws[1]:
        c.fill, c.font, c.alignment = fill, Font(color="FFFFFF", bold=True), Alignment(wrap_text=True)
    for r in rows:
        ws.append(r)
    for col in ws.columns:
        ws.column_dimensions[col[0].column_letter].width = max(14, min(48, max(len(str(c.value or "")) for c in col) + 2))


VEHICLE_RATES_HEADERS = [
    "From City",
    "To City",
    "Vehicle Type",
    "Distance (KM)",
    "Rate Per KM (INR)",
    "Max Allowed Amount (INR)",
    "Bidirectional (YES/NO)",
    "Notes",
]


def ensure_vehicle_rates_sheet(path: Path) -> bool:
    """Add the Vehicle_Rates sheet to an existing TADA_Rules_Master.xlsx if missing."""
    if not path.exists():
        return False
    wb = openpyxl.load_workbook(path)
    if "Vehicle_Rates" in wb.sheetnames:
        return False
    ws = wb.create_sheet("Vehicle_Rates")
    _style(ws, VEHICLE_RATES_HEADERS, [])
    ws["J1"] = "INSTRUCTIONS"
    ws["K1"] = (
        "Add city-to-city vehicle rates here. Fill Max Allowed Amount (INR), or Distance (KM) + Rate Per KM "
        "(or leave Rate Per KM blank for Bike/Car to use Settings rates). Employees may claim <= allowed amount, "
        "not more. Cab/Taxi is verified from the uploaded cab supporting bill."
    )
    wb.save(path)
    return True


def create_tada_workbook(path: Path, overwrite: bool = False) -> Path:
    if path.exists() and not overwrite:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Lodging_DA"
    rows = []
    for band, label in BAND_LABELS.items():
        lod, da = DEFAULT_LODGING[band], DEFAULT_DA[band]
        rows.append([band, label, *(lod[c] if lod[c] is not None else "Actual" for c in "ABC"),
                     *(da[c] if da[c] is not None else "Actual" for c in "ABC"), DEFAULT_MAX_CLASS[band]])
    _style(ws, ["Band", "Designations", "Lodging A", "Lodging B", "Lodging C", "DA A", "DA B", "DA C",
                "Max Travel Class (air/ac12/ac3/basic)"], rows)

    ws = wb.create_sheet("City_Category")
    _style(ws, ["City", "Category"], [[c, "A"] for c in CITY_A] + [[c, "B"] for c in CITY_B])

    ws = wb.create_sheet("Settings")
    _style(ws, ["Setting", "Value"], [[k, v] for k, v in DEFAULT_SETTINGS.items()] + [["policy_version", POLICY_VERSION]])

    ws = wb.create_sheet("Vehicle_Rates")
    _style(ws, VEHICLE_RATES_HEADERS, [])
    ws["J1"] = "INSTRUCTIONS"
    ws["K1"] = (
        "Add city-to-city vehicle rates here. Fill Max Allowed Amount (INR), or Distance (KM) + Rate Per KM "
        "(or leave Rate Per KM blank for Bike/Car to use Settings rates). Employees may claim <= allowed amount, "
        "not more. Cab/Taxi is verified from the uploaded cab supporting bill."
    )
    wb.save(path)
    return path


def load_tada_rules(path: Path) -> TADARules:
    """Read the workbook (creating it from the policy defaults if missing)."""
    create_tada_workbook(path)
    ensure_vehicle_rates_sheet(path)
    rules = TADARules(city_category={})
    rules.city_category = {}
    wb = openpyxl.load_workbook(path, data_only=True)

    def num(v: Any) -> float | None:
        if v is None or str(v).strip().lower() in ("", "actual", "actuals", "na", "n/a", "-"):
            return None
        return float(v)

    if "Lodging_DA" in wb.sheetnames:
        for row in wb["Lodging_DA"].iter_rows(min_row=2, values_only=True):
            if not row or not row[0] or str(row[0]).strip() not in BAND_LABELS:
                continue
            band = str(row[0]).strip()
            rules.lodging[band] = {c: num(row[2 + i]) for i, c in enumerate("ABC")}
            rules.da[band] = {c: num(row[5 + i]) for i, c in enumerate("ABC")}
            cls = str(row[8] or "").strip().lower()
            if cls in TRAVEL_CLASS_RANK:
                rules.max_class[band] = cls
    if "City_Category" in wb.sheetnames:
        for city, cat in wb["City_Category"].iter_rows(min_row=2, max_col=2, values_only=True):
            if city and str(cat or "").strip().upper() in ("A", "B"):
                rules.city_category[str(city).strip().lower()] = str(cat).strip().upper()
    if not rules.city_category:
        rules.city_category = {c.lower(): "A" for c in CITY_A} | {c.lower(): "B" for c in CITY_B}
    if "Settings" in wb.sheetnames:
        for key, val in wb["Settings"].iter_rows(min_row=2, max_col=2, values_only=True):
            if key == "policy_version" and val:
                rules.version = str(val)
            elif key in DEFAULT_SETTINGS and val not in (None, ""):
                rules.settings[key] = float(val)
    if "Vehicle_Rates" in wb.sheetnames:
        for row in wb["Vehicle_Rates"].iter_rows(min_row=2, max_col=8, values_only=True):
            if not row or not row[0] or not row[1] or not row[2]:
                continue
            from_city = str(row[0]).strip()
            to_city = str(row[1]).strip()
            vehicle_type = str(row[2]).strip()
            bidir_raw = str(row[6] if len(row) > 6 and row[6] is not None else "YES").strip().upper()
            bidirectional = bidir_raw not in {"NO", "FALSE", "0", "N"}
            rules.vehicle_rates.append(
                VehicleRateRule(
                    from_city=from_city,
                    to_city=to_city,
                    vehicle_type=vehicle_type,
                    distance_km=num(row[3]) if len(row) > 3 else None,
                    rate_per_km=num(row[4]) if len(row) > 4 else None,
                    max_allowed_amount=num(row[5]) if len(row) > 5 else None,
                    bidirectional=bidirectional,
                    notes=str(row[7] or "").strip() if len(row) > 7 else "",
                )
            )
    return rules
