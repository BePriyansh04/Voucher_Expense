"""Create and load Desire Energy's configurable Expense_Rules_Master.xlsx workbook."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

logger = logging.getLogger(__name__)


# Abbreviations iERP uses in Expense Group / Subgroup names, mapped to the words
# the policy workbook spells out. Applied on word boundaries only, so "exp" in
# "export" is untouched.
_ABBREVIATIONS: dict[str, str] = {
    "exp": "expense",
    "exps": "expense",
    "expn": "expense",
    "chrg": "charge",
    "chrgs": "charge",
    "maint": "maintenance",
    "mtce": "maintenance",
    "repr": "repair",
    "matl": "material",
    "mat": "material",
    "equip": "equipment",
    "veh": "vehicle",
    "ins": "insurance",
    "a c": "ac",
    "r and m": "repair and maintenance",
    # iERP writes "Repair & Maintenance-Others" where Annexure 1 says
    # "Repair & Maintenance Other". Left unmapped, every voucher under that head
    # is reported as "not an approved company expense head" -- a false DISAPPROVE
    # that also cascades into a false subgroup failure.
    "others": "other",
}


def normalize_label(text: str | None) -> str:
    """Normalize expense group/subgroup labels for minor spelling/plural tolerance."""
    if not text:
        return ""
    cleaned = text.strip().lower()
    cleaned = cleaned.replace("&", " and ")
    cleaned = cleaned.replace("stationary", "stationery")
    cleaned = cleaned.replace("loaring", "loading")
    cleaned = cleaned.replace("unloaring", "unloading")
    cleaned = re.sub(r"[^a-z0-9]+", " ", cleaned).strip()
    # "etc" is filler, and iERP and the master disagree on whether it gets an
    # "&" in front of it: "Cooking etc. Exp." against "Cooking & etc. Expense".
    cleaned = re.sub(r"\betc\b", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    # Normalize trailing plural 'expenses' -> 'expense' / 'charges' -> 'charge'
    cleaned = re.sub(r"\bexpenses\b", "expense", cleaned)
    cleaned = re.sub(r"\bcharges\b", "charge", cleaned)

    # iERP abbreviates words that the policy workbook spells out, e.g. the ERP's
    # "Material Used at Site Exp" against Annexure 1's "Material Used at site
    # Expense". Left unexpanded these look like different subgroups, and the
    # agent reports a valid subgroup as "not valid under Expense Group ..." --
    # a confident, wrong DISAPPROVE.
    for short, full in _ABBREVIATIONS.items():
        cleaned = re.sub(rf"\b{short}\b", full, cleaned)

    # Re-apply singularisation in case an expansion introduced a plural.
    cleaned = re.sub(r"\bexpenses\b", "expense", cleaned)
    cleaned = re.sub(r"\bcharges\b", "charge", cleaned)

    # Drop a trailing generic noun. iERP and the policy workbook disagree on
    # whether to append it: the ERP's "Diesel & Petrol" is Annexure 1's
    # "Diesel & Petrol Expense". Without this, a valid subgroup is reported as
    # "not valid under Expense Group ..." -- a confident, wrong DISAPPROVE.
    # Verified not to merge any two of the 60 Annexure 1 rules.
    cleaned = re.sub(r"\s*\b(expense|charge)\b\s*$", "", cleaned).strip()
    return cleaned.strip()


# The expense master: which expense heads exist and what each must be supported
# by. Changing these changes what the agent approves, so the version below is
# stored on every checked line - a line checked under an older master is checked
# again rather than trusted.
POLICY_VERSION = "v2.3-Desire-Expense-Master-Restructured"

# Official Annexure 1 mapping from Desire Energy Solutions Pvt. Ltd. Expense Voucher Policy
ANNEXURE_1_RULES: list[tuple[str, str, str, bool, bool, bool, str]] = [
    # (Expense Group, Expense Subgroup, Required Document Type, Mandatory, Payment Proof Req, Bill Req, Additional Instructions)
    # Generated from "Expense_Master_Restructured", the expense master Accounts
    # maintains. That sheet keeps the documents and the exceptions in columns of
    # their own, one row per head, so neither has to be guessed apart from the
    # other. The last column here is the sheet's exception wording kept verbatim,
    # with its bullets written as "|": it is what tells a reviewer, and Gemini,
    # when a missing invoice is allowed and what has to be there instead, and it
    # is read as a rule rather than shown as a note.
    ("Annual Certification Charges", "Annual Certification Charges", "Form copy", True, False, True,
     ""),
    ("Annual Certification Charges", "Annual DSC Charges", "UPI + INVOICE/UPI/CASH VOUCHER", True, True, True,
     ""),
    ("Consumable Material Expense", "Material Used at site Expense", "Invoice + UPI", True, True, True,
     "Exception 1 - If invoice are not available so cash voucher attach and GPS photo or UPI Payment more than 60 percent | Cash voucher / GPS photo | UPI (More than 60%)"),
    ("Consumable Material Expense", "Tools & Equipment", "UPI + Material Details (Item Description, Qty, Rate, Value)", True, True, False,
     "Exception 1 - If UPI are not available so cash voucher attach and GPS photo or UPI Payment more than 60 percent | Cash voucher / GPS photo | Invoice"),
    ("Festival Expense", "Festival Expense", "Invoice + UPI", True, True, True,
     "Exception - If invoice are not available and Voucher Amount <2000 then attach UPI/cash voucher and GPS photo | cash voucher/UPI | GPS"),
    ("Food & Facility Expense", "Refreshment Expense", "Invoice", True, False, True,
     ""),
    ("Food & Facility Expense", "On site Food Expense", "UPI", True, True, False,
     "Exception - if client refreshment expenses than approval on the basis | cash voucher / UPI"),
    ("Food & Facility Expense", "Daily Food Exp. (Vegetable, Grocery & etc.)", "Cash Voucher with Project Manager Sign which include Purpose + No of People & Location/Invoice/UPI", True, True, True,
     "Exception- If cash voucher not attach than approval on the basis of - 1 Excel sheet attach with proper Grocery item & employee name. 2 UPI / cash voucher"),
    ("Food & Facility Expense", "Utensil, Gas, Crockery, Cooking & etc. Expense", "Cash Voucher with Project Manager Sign which include Purpose + No of People & Location/Invoice/UPI", True, True, True,
     "Exceptions- If Invoice and UPI are not provide than approval as per cash voucher - (utensils, gas,crockery) | Cash voucher | GPS / UPI"),
    ("Food & Facility Expense", "Food & Facility Expense", "Invoice + UPI", True, True, True,
     "Exceptions - If invoice or UPI are not available than 1 cash voucher (DA amount Detail clear day to day) | HOD Mail approval Exception - If invoice are not available so approval than | cash voucher | UPI more than 50 %"),
    ("Guest House Facility", "Water Expense", "Invoice", True, False, True,
     "Exception - If water expenses Invoice and upi not available than approval On the basis of | Cash payment voucher/UPI | GPS photo"),
    ("Guest House Facility", "Guest house Cleaning Expense", "UPI", True, True, False,
     "Exceptions - if cleaning expenses are incurred than approval on the basis of | cash voucher with full details (date, Name) / UPI payment proof"),
    ("Guest House Facility", "Guest House Repair & Maintenance", "Cash Voucher with full details - Name, Contact No + INVOICE/cash voucher + UPI", True, True, True,
     ""),
    ("Guest House Facility", "Guest House Setup Expense", "Cash Voucher with full details - Name, Contact No + INVOICE/cash voucher + UPI and GPS photo", True, True, True,
     ""),
    ("Insurance Vehicle", "Vehicle Insurance", "Policy Copy cum Invoice + UPI", True, True, True,
     ""),
    ("Legal Agreements & Documentation", "All Agreements Charges", "Agreement Copy", True, False, True,
     ""),
    ("Legal Agreements & Documentation", "Stamp Duty Charge", "UPI / Cash Voucher with full details - Name, Contact No", True, True, True,
     ""),
    ("Loading & Unloading Charges", "Loading & Unloading Charges", "Purchase Invoice / Delivery Challan / E-way Bill & LR Copy + GPS Photo - Front and back with material + UPI + Approval from TL/Project Team/HOD if amount is more than Rs.2000 + Cash Voucher with full details - Name, Sign, Contact No.", True, True, True,
     "Exception - If above document are not Attach than approval on the basis of Labour hire | cash voucher / UPI | GPS photo"),
    ("Membership/Entrance and subscription Charge", "Membership/Entrance and subscription Charge", "Invoice / Receipt & UPI with HOD approval", True, True, True,
     ""),
    ("Official Tour Expense", "Diesel & Petrol Expense", "Original Invoice with Vehicle No", True, False, True,
     ""),
    ("Official Tour Expense", "Fastag/ Toll tax", "Log Book + Statement of Fastag/UPI (Vehicle No. attached with UPI screenshot)", True, True, True,
     ""),
    ("Official Tour Expense", "Boarding & lodging Expense", "UPI", True, True, False,
     "If boarding and lodging expenses incurred than approval on the basis of | Invoice | UPI"),
    ("Official Tour Expense", "Taxi / Fare Charge", "Statement of Fastag", True, False, True,
     "If taxi/fare charges incurred than approval on the basis of | cash voucher/UPI"),
    ("Official Tour Expense", "Food & beverage Expense", "Invoice Company Name & UPI", True, True, True,
     ""),
    ("Operation & Maintenance", "Site Maintenance Repair Expense", "Invoice / UPI (or both)", True, True, True,
     ""),
    ("Operation & Maintenance", "Plant & Machinery Repair Expense", "GPS Photo", True, False, False,
     "Exception - If Payment date of invoice pre or post 10 days approval on the basis of Upi payment proof.. | UPI payment proof is clearly | Invoice"),
    ("Operation & Maintenance", "Loaring /Unloaring of Pump Motor In Tubewell", "Cash Voucher with full details - Reason, Name, Sign, & Contact No.", True, False, True,
     "if Loring/Unloaring of pump house than approval on the basis of | cash voucher/Invoice/Excel sheet (expenses wise) | UPI (More than 60 %)"),
    ("Operation & Maintenance", "Wages & labour hiring charge", "Cash Voucher with full details - Reason, Name, Sign, & Contact No.", True, False, True,
     "- If wages and labour hiring than approval on the basis of - | Cash payment voucher | GPS photo"),
    ("Other Expense", "News Paper Expense", "Invoice", True, False, True,
     ""),
    ("Other Expense", "First Aid Expense", "UPI", True, True, False,
     "Exceptions If first aid expenses incurred than approval on the basis - | cash voucher (with detail) | GPS photo"),
    ("Other Expense", "Other Exp. Project", "Pre-Approval from HOD / PD", True, False, False,
     "Exception If other expenses more than Rs 10000 than allowed HOD approval (mail approval supporting) | cash voucher/ Invoice /UPI"),
    ("PMC Expense", "Loading/Unloading Charges", "Purchase Invoice / Delivery Challan / E-way Bill & LR Copy", True, False, True,
     ""),
    ("PMC Expense", "Loading/Unloading Charges Internal Stock Transfer", "GPS Photo", True, False, False,
     ""),
    ("PMC Expense", "Freight & Transportation", "Cash Voucher with full details - Name, Sign, Contact No.", True, False, True,
     ""),
    ("PMC Expense", "Freight & Transportation Internal Stock Transfer", "Approval from TL/HOD if amount is more than Rs.2000", True, False, False,
     "- If wages and labour hiring than approval on the basis of - | Cash payment voucher | GPS photo"),
    ("PMC Expense", "Insurance Expense", "UPI if amount is more than Rs.2000 - UPI etc.", True, True, False,
     ""),
    ("PMC Expense", "Legal expenses", "", True, False, False,
     "Exception - If Legal expenses head fill Suppoting required for Approval - | Agreement document / cash voucher attach"),
    ("Power & Fuel Expense", "Diesel & Petrol Expense", "Invoice & UPI", True, True, True,
     ""),
    ("Printing & Stationary Expense", "Courier Expense", "Invoice with Company Name", True, False, True,
     "Exception - If courier expenses fill in sub heading approval than | Courier slip / UPI"),
    ("Printing & Stationary Expense", "Printing & Stationary Expense", "UPI", True, True, False,
     "Exception - if fill in printing and stationary voucher approval than amount not more than 1000 | GPS photo / cash voucher / cash memo | UPI (more than 50 %)"),
    ("Pure Agent Expense", "Repair & Maintenance Vehicle", "Invoice - with respective Company Name + UPI + GPS Photo", True, True, True,
     ""),
    ("Pure Agent Expense", "Insurance Expense", "GPS Photo + Policy Copy cum Invoice + UPI/Cash voucher", True, True, True,
     ""),
    ("Pure Agent Expense", "Tyre Replace", "Policy copy", True, False, True,
     "Exception - if expenses incurred not more than Rs 1000 than approval on the basis | GPS photo (with Vehicle no.) | UPI / cash voucher Exception - 2 If invoice or UPI not attach than approval on the basis of | Invoice /UPI | GPS"),
    ("Repair & Maintenance -Computer & Accessories", "Repair & Maintenance -Computer & Accessories", "Invoice & UPI with IT Department Approval", True, True, True,
     "Exception -1 If cartage refilling than approval on the basis of without IT department approval amount not more than 2000 | Invoice/cash voucher/cash memo/UPI | GPS photo attach"),
    ("Repair & Maintenance Other", "Ro Repair Expense", "Invoice", True, False, True,
     ""),
    ("Repair & Maintenance Other", "Office Facility Expense", "UPI", True, True, False,
     ""),
    ("Repair & Maintenance Other", "AC Repair Maintenance", "Approval from TL/HOD if amount is more than Rs.2000", True, False, False,
     "Exception-1 if invoice and UPI are not available than approval on the basis of amount not more than Rs. 2000 | Cash voucher / cash memo / UPI / invoice | GPS photo"),
    ("Repair & Maintenance Vehicle", "Repair & Maintenance Vehicle Expense", "Invoice - with Company Name & UPI", True, True, True,
     ""),
    ("Repair & Maintenance Vehicle", "Tyre & Accessories Replacement Exp.", "Pre-Approval from Admin Department", True, False, False,
     "Exception-1 If Invoice are not available than approval on the basis of amount not more than Rs.2000 | Cash voucher/Cash Memo/UPI/Invoice | GPS photo Exception 2 If invoice are more than Rs 2000 than approval on the basis of | Invoice | GPS photo | UPI Or Cash voucher"),
    ("Rewards & Recognition", "Kaizen Rewards", "Invoice & UPI", True, True, True,
     ""),
    ("Rewards & Recognition", "Miscellaneous Rewards", "Approval from HR Department", True, False, False,
     ""),
    ("Software Subscription and Renewal Charges", "Software Subscription and Renewal Charges", "Invoice & UPI with HOD Approval", True, True, True,
     ""),
    ("Staff Welfare Expense", "Birthday celebrations Expense", "Invoice with Company Name + Invoice /cash voucher", True, False, True,
     ""),
    ("Staff Welfare Expense", "Department Treat", "UPI & HOD Approval", True, True, False,
     ""),
    ("Stock Insurance Expense", "Stock At Godown Insurance", "Policy copy cum Invoice", True, False, True,
     ""),
    ("Stock Insurance Expense", "Stock In Transit Insurance", "UPI", True, True, False,
     ""),
    ("Telephone & Mobile Expense", "Mobile Bill", "Invoice / Bill copy", True, False, True,
     ""),
    ("Telephone & Mobile Expense", "Internet Bill", "UPI", True, True, False,
     "Exception - If Invoice are not available than UPI payment screenshot attach With vendor name. Exception - If UPI are not available than Approval on the basis of Invoice Exceptions - If invoice are not raised Desire name so we can approve particular name of bill ."),
    ("Testing Expense", "Testing At Site", "Invoice with Company Name", True, False, True,
     ""),
    ("Testing Expense", "Testing Fees to Govt.", "UPI + PD Approval", True, True, False,
     ""),
    ("Training & Development", "Training & Development", "Invoice & UPI", True, True, True,
     ""),
    ("Transportation Freight & Cartage", "Transportation Freight & Cartage", "Purchase Invoice / Delivery Challan / E-way Bill & LR Copy + GPS Photo + Cash Voucher with full details - Name, Sign, Contact No. + Approval from TL/HOD if amount is more than Rs.2000 + UPI + Cash Voucher with full details - Name/UPI", True, True, True,
     "Exception - 1 If Amount read only on Cash voucher or UPI payment proof - | GPS photo | cash voucher / UPI payment - If wages and labour hiring than approval on the basis of - | Cash payment voucher | GPS photo"),
    ("Rent", "Guest house Rent", "Cash voucher / UPI", True, True, True,
     ""),
    ("Rent", "Office Rent", "Mail approval for HOD screen shot attached", True, False, False,
     ""),
    ("Rent", "Godown Rent", "", False, False, False,
     ""),
    ("Rent", "Plant Rate", "", False, False, False,
     ""),
    ("FHTC connection expenses", "Material expenses - Inhouse", "Cash voucher/Invoice /UPI", True, True, True,
     ""),
    ("FHTC connection expenses", "FHTC connection expensees", "Cash voucher attach proper sealed and signature for labour day by day OR Excel sheet attach Day by day with proper signature", True, False, True,
     ""),

]

ANNEXURE_2_TEAM_MATRIX: list[tuple[str, str, str]] = [
    ("Project Team", "Consumable Material Expense", "Purchase of material & Tools for site work"),
    ("Project Team", "Food & Facility Expense", "Refreshment Expense"),
    ("Project Team", "Loading & Unloading Charges", "Loading-unloading expense of Desire material"),
    ("Project Team", "Operation & Maintenance", "All type of site maintenance expenses like plant & machine repair, labour hiring charges, loading-unloading expenses"),
    ("Project Team", "Power & Fuel Expense", "Machine Fuel expenses like DG set etc."),
    ("Project Team", "Printing & Stationary Expense", "Printing, Stationery and Courier expense"),
    ("Project Team", "Testing Expense", "Testing Expenses"),
    ("Project Team", "Transportation Freight & Cartage", "Transport expense of Desire owned material"),
    ("Support Team - Admin Department", "Food & Facility Expense", "Food expense of site/Officials/facility expenses at Guest house/office"),
    ("Support Team - Admin Department", "Festival Expense", "Festivals celebration expense"),
    ("Support Team - Admin Department", "Guest House Facility", "All kind of Guest house expenses including setup"),
    ("Support Team - Admin Department", "Legal Agreements & Documentation Charges", "All agreement expenses like stamp purchase, typing/notary expense"),
    ("Support Team - Admin Department", "Power & Fuel Expense", "Machine Fuel expenses like DG set etc."),
    ("Support Team - Admin Department", "Printing & Stationary Expense", "Printing, Stationery and Courier expense"),
    ("Support Team - Admin Department", "Pure Agent Expense", "Repair, Insurance expense of GA Infra owned vehicle"),
    ("Support Team - Admin Department", "Repair & Maintenance -Computer & Accessories", "Repair expense of Computer & Accessories"),
    ("Support Team - Admin Department", "Repair & Maintenance Other", "Office facility repair & maintenance expense"),
    ("Support Team - Admin Department", "Repair & Maintenance Vehicle", "Repair expense of Desire owned vehicle"),
    ("Support Team - Admin Department", "Telephone & Mobile Expense", "Internet bill expense of office/guest house"),
    ("Support Team - MMC Department", "Loading & Unloading Charges", "Loading-unloading expense of Desire owned material"),
    ("Support Team - MMC Department", "PMC Expense", "Transportation, Loading/Unloading, Insurance, legal expense on behalf of GA Infra"),
    ("Support Team - MMC Department", "Transportation Freight & Cartage", "Transport expense of Desire owned material"),
    ("HO Team", "Annual Certification Charges", "Certification expenses of company"),
    ("HO Team", "Festival Expense", "Festivals celebration expense"),
    ("HO Team", "Food & Facility Expense", "Food expense of site/Officials/facility expenses at Guest house/office"),
    ("HO Team", "Guest House Facility", "All kind of Guest house expenses including setup"),
    ("HO Team", "Insurance Vehicle", "Insurance expense of Desire owned vehicle"),
    ("HO Team", "Legal Agreements & Documentation Charges", "All agreement expenses like stamp purchase, typing/notary expense"),
    ("HO Team", "Membership/Entrance and subscription Charge", "Membership & Subscription expenses"),
    ("HO Team", "Printing & Stationary Expense", "Printing, Stationery and Courier expense"),
    ("HO Team", "Pure Agent Expense", "Repair, Insurance expense of GA Infra owned vehicle"),
    ("HO Team", "Repair & Maintenance -Computer & Accessories", "Repair expense of Computer & Accessories"),
    ("HO Team", "Repair & Maintenance Other", "Office facility repair & maintenance expense"),
    ("HO Team", "Repair & Maintenance Vehicle", "Repair expense of Desire owned vehicle"),
    ("HO Team", "Rewards & Recognition", "Miscellaneous rewards expense"),
    ("HO Team", "Software Subscription and Renewal Charges", "Software Subscription and Renewal Charges"),
    ("HO Team", "Staff Welfare Expense", "Welfare Expenses of staff"),
    ("HO Team", "Stock Insurance Expense", "Godown / In Transit stock insurance expense"),
    ("HO Team", "Training & Development", "Employee training expense"),
]


# --------------------------------------------------------------------------
# The exception wording in the master's last column
# --------------------------------------------------------------------------
# Every head that has one reads the same way: "If <document> are not available
# than approval on the basis of <a> / <b> / <c>". Read as prose it is only a
# note for a human; read as a rule it is what decides the voucher, because a
# claim that fails the primary requirement can still be approved on one of the
# substitutes. Several carry a money condition - "amount not more than Rs
# 2000", "Voucher Amount <2000" - which has to hold before the substitutes do.

#: Document kinds the exceptions name, and how they are written in the sheet.
DOCUMENT_KINDS: list[tuple[str, str]] = [
    ("cash_voucher", r"cash (?:payment )?voucher|cash memo"),
    ("gps_photo", r"gps\s*(?:photo)?"),
    ("upi", r"\bupi\b|payment proof|payment slip|payment screenshot"),
    ("invoice", r"\binvoice\b|bill copy|cash bill|\bbill\b"),
    ("challan", r"delivery challan|\bchallan\b|e-?way bill|\blr copy\b"),
    ("approval", r"hod (?:mail )?approval|mail approval|approval from|pre-?approval|it department approval"),
    ("excel_sheet", r"excel sheet"),
    ("courier_slip", r"courier slip"),
    ("ticket", r"\bticket\b"),
    ("agreement", r"\bagreement\b"),
    ("policy_copy", r"policy copy"),
    ("statement", r"statement of fastag|fastag|\bstatement\b"),
]

_AMOUNT = r"(?:rs\.?\s*)?([\d,]+(?:\.\d+)?)"


@dataclass(frozen=True)
class MasterException:
    """One "Exception - ..." sentence from the master, read as a rule.

    `requires` is the exception's bullet list: one group per bullet, each
    holding the documents that bullet accepts. The sheet writes a bullet per
    thing it wants and separates alternatives inside a bullet with "/", so
    "Cash payment voucher/UPI | GPS photo" means a payment AND a photo, with
    the payment satisfied either way. Flattening that to one list would
    approve a claim that brought only the photo.
    """

    text: str
    accepts: frozenset[str]
    requires: tuple[frozenset[str], ...] = ()
    max_amount: float | None = None
    min_amount: float | None = None

    def satisfied_by(self, present: set[str], missing: str = "") -> bool:
        """True when everything this exception asks for is attached.

        The document the exception excuses may appear in its own text, because
        the sheet repeats it in the condition - "If invoice are not available
        ... | Invoice". That one is missing by definition, so it never counts
        towards satisfying the exception.
        """
        usable = present - ({missing} if missing else set())
        if not usable:
            return False
        if self.requires:
            return all(group & usable for group in self.requires)
        return bool(self.accepts & usable)

    def applies_to_amount(self, amount: float) -> bool:
        if self.max_amount is not None and amount > self.max_amount:
            return False
        if self.min_amount is not None and amount < self.min_amount:
            return False
        return True


def _money(raw: str) -> float | None:
    try:
        return float(raw.replace(",", ""))
    except ValueError:
        return None


def parse_exceptions(instructions: str) -> list[MasterException]:
    """Split the master's exception column into rules.

    Each sentence names the documents a reviewer may approve on instead. The
    documents are collected from the whole sentence rather than only the part
    after "basis of": the sheet writes the list in several shapes ("attach X
    and Y", "basis of X / Y", a bare "X / Y / Z" tail) and the one thing they
    share is that every document named in an exception is one that settles it.
    """
    text = (instructions or "").strip()
    if not text:
        return []

    out: list[MasterException] = []
    for sentence in re.split(r"(?=Exception)", text, flags=re.I):
        sentence = sentence.strip()
        if not sentence:
            continue
        low = sentence.lower()

        # "not more than Rs 2000", "amount <2000"
        max_amount = None
        m = re.search(r"(?:not more than|less than|below|under|upto|up to)\s*" + _AMOUNT, low)
        if m is None:
            m = re.search(r"<\s*" + _AMOUNT, low)
        if m is not None:
            max_amount = _money(m.group(1))

        # "more than Rs 10000" - but not "UPI more than 60 percent", which is a
        # share of the payment, not a limit on the claim.
        min_amount = None
        m = re.search(r"more than\s*" + _AMOUNT + r"(?!\s*(?:%|per ?cent))", low)
        if m is not None and "not more than" not in low[max(0, m.start() - 4):m.end()]:
            min_amount = _money(m.group(1))

        accepts = {kind for kind, pattern in DOCUMENT_KINDS if re.search(pattern, low, re.I)}
        if not accepts:
            continue

        # The bullets, where the sheet has them. Only the part after the
        # condition is read: the condition names the document that is missing,
        # and treating it as a bullet would ask for the very thing the
        # exception exists to excuse.
        groups: list[frozenset[str]] = []
        if "|" in sentence:
            for bullet in sentence.split("|")[1:]:
                kinds = {kind for kind, pattern in DOCUMENT_KINDS
                         if re.search(pattern, bullet, re.I)}
                if kinds:
                    groups.append(frozenset(kinds))

        out.append(MasterException(text=sentence, accepts=frozenset(accepts),
                                   requires=tuple(groups),
                                   max_amount=max_amount, min_amount=min_amount))
    return out


@dataclass
class SupportingRequirement:
    expense_group: str
    expense_subgroup: str
    required_document_type: str
    mandatory: bool
    payment_proof_required: bool
    bill_required: bool
    additional_instructions: str
    # True for tour lines: no sealed-invoice / self-declaration exemptions
    # (TADA 6b: payment proof is mandatory in all cases).
    no_exemptions: bool = False
    # True where the tour check points approve "on the basis of" a choice of
    # documents - "Ticket / UPI", "Cash voucher / UPI / booking invoice". Any
    # one of them settles the claim, so demanding a bill AND a payment proof
    # would fail a voucher the policy accepts. Something must still be
    # attached; the choice is which, not whether.
    any_one_of: bool = False

    def document_unspecified(self) -> bool:
        """True when the master lists this head but never says what supports it.

        Different from a head that genuinely needs no document - tour Daily
        Allowance, which says as much in its instructions. Here nothing was
        written at all, which is a gap in the master rather than a decision in
        it, and not one the agent should settle in either direction.
        """
        return not (self.required_document_type or "").strip() and not (self.additional_instructions or "").strip()


# Typing errors in iERP's own dropdowns. "Transporation Freight & Cartage" is
# what the ERP offers; the master spells it correctly. Treating the two as
# different heads reports a perfectly ordinary voucher as using an expense
# subgroup that does not exist under its group - a confident, wrong DISAPPROVE.
#
# Only near-identical labels are joined, and only when the exact name is not
# found, so two genuinely different heads cannot be merged.
CLOSE_ENOUGH = 0.92


def resolve_group(group: str, known: Any) -> str | None:
    """Find an expense group among `known`, allowing for a typo in iERP's own
    dropdown. Same cutoff, and the same reason: "Transporation Freight &
    Cartage" is a real head spelled wrong, not an unapproved one."""
    import difflib

    key = normalize_label(group)
    if not known or key in known:
        return key if key in known else None

    best, best_score = None, 0.0
    for candidate in known:
        score = difflib.SequenceMatcher(None, key, candidate).ratio()
        if score > best_score:
            best, best_score = candidate, score
    if best is not None and best_score >= CLOSE_ENOUGH:
        logger.info("Read expense group %r as %r (%.0f%% match).", group, best, best_score * 100)
        return best
    return None


def resolve_pair(group: str, subgroup: str, known: Any) -> tuple[str, str] | None:
    """Find (group, subgroup) among `known` keys, allowing for a typo.

    Returns the matching normalised key, or None when there is nothing close.
    """
    import difflib

    key = (normalize_label(group), normalize_label(subgroup))
    if not known or key in known:
        return key if key in known else None

    best, best_score = None, 0.0
    for candidate in known:
        score = (difflib.SequenceMatcher(None, key[0], candidate[0]).ratio()
                 + difflib.SequenceMatcher(None, key[1], candidate[1]).ratio()) / 2
        if score > best_score:
            best, best_score = candidate, score
    if best is not None and best_score >= CLOSE_ENOUGH:
        logger.info("Read expense head %r / %r as %r / %r (%.0f%% match).",
                    group, subgroup, best[0], best[1], best_score * 100)
        return best
    return None

_CONDITIONAL_APPROVAL_RE = re.compile(
    r"(approval from [^;.]+?)\s+if\s*(?:amount\s+is\s+)?(?:>|more than)\s*rs\.?\s*([\d,]+)",
    re.IGNORECASE,
)


def requirement_components(req: SupportingRequirement | None, amount: float = 0.0) -> list[str]:
    """Split an Annexure 1 requirement into the individual documents it asks for.

    "Invoice & Payment Proof + HOD Approval" -> ["Invoice & Payment Proof", "HOD Approval"].
    Conditional approvals written in the additional instructions ("Approval from
    TL/HOD if > Rs.2000") are added only when the claimed amount crosses the limit.

    These are the exact strings Gemini is shown and asked to tick off per document,
    and the same strings the validator later looks for, so both sides must use this
    one function.
    """
    if req is None:
        return []
    parts = [p.strip() for p in re.split(r"\s\+\s", req.required_document_type or "") if p.strip()]
    for match in _CONDITIONAL_APPROVAL_RE.finditer(req.additional_instructions or ""):
        label = match.group(1).strip()
        limit = float(match.group(2).replace(",", ""))
        if amount > limit:
            label = label[0].upper() + label[1:]
            if not any(normalize_label(label) == normalize_label(p) for p in parts):
                parts.append(label)
    return parts


@dataclass
class ExpenseRules:
    """In-memory rules loaded from Expense_Rules_Master.xlsx."""

    policy_version: str = POLICY_VERSION
    allowed_mappings: dict[tuple[str, str], bool] = field(default_factory=dict)
    allowed_groups: set[str] = field(default_factory=set)
    supporting_requirements: dict[tuple[str, str], SupportingRequirement] = field(default_factory=dict)
    employee_projects: list[dict[str, str]] = field(default_factory=list)
    strict_employee_project_master: bool = False
    max_voucher_amount: float = 100000.0
    max_cash_payment: float = 2000.0
    self_declaration_max: float = 500.0
    invoice_without_payment_proof_max: float = 5000.0
    max_claim_delay_days: int = 7
    allowed_date_diff_days: int = 7
    amount_comparison_basis: str = "ERP Amount Including Tax (Amt)"
    gst_treatment: str = "GST component requires Company GSTN and valid GST tax invoice; otherwise GST not reimbursable."
    rounding_tolerance: float = 1.0
    partial_payment_allowed: bool = False
    split_payment_allowed: bool = False
    team_allowed_groups: dict[str, set[str]] = field(default_factory=dict)
    # TA/DA Policy limits for tour vouchers (modules.tada_rules.TADARules), if loaded.
    tada: Any = None


def _style_sheet(ws: Any, headers: list[str], rows: list[list[Any]]) -> None:
    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)

    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    for r in rows:
        ws.append(r)

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(1, len(rows) + 1)}"

    for col_idx in range(1, len(headers) + 1):
        max_len = len(str(headers[col_idx - 1]))
        for row_idx in range(2, len(rows) + 2):
            val = ws.cell(row=row_idx, column=col_idx).value
            if val is not None:
                max_len = max(max_len, min(len(str(val)), 55))
            ws.cell(row=row_idx, column=col_idx).alignment = Alignment(vertical="top", wrap_text=True)
        ws.column_dimensions[get_column_letter(col_idx)].width = max(max_len + 4, 14)


def workbook_policy_version(path: Path) -> str:
    """The policy version a saved workbook was written under, or "" if unreadable."""
    if not path.exists():
        return ""
    try:
        # read_only keeps a handle on the file, and the caller's next move is to
        # rename it, which Windows refuses while it is open. Hence the close.
        wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
        try:
            if "Policy_Versions" not in wb.sheetnames:
                return ""
            for row in wb["Policy_Versions"].iter_rows(min_row=2, values_only=True):
                if row and row[0]:
                    return str(row[0]).strip()
        finally:
            wb.close()
    except Exception as exc:  # noqa: BLE001 - a bad file must not stop the run
        logger.warning("Could not read the policy version from %s: %s", path, exc)
    return ""


def create_master_rules_workbook(path: Path, overwrite: bool = False) -> Path:
    """Generate master/Expense_Rules_Master.xlsx from Desire Energy's official policy.

    A workbook written under an older expense master is replaced, keeping the
    old one beside it. Leaving it would be worse than it looks: the file wins
    over the built-in rules, so an agent shipped with a new master would go on
    judging vouchers by the previous one, silently and with no sign of it.
    """
    if path.exists() and not overwrite:
        found = workbook_policy_version(path)
        if found == POLICY_VERSION:
            return path
        backup = path.with_name(f"{path.stem}_{found or 'unversioned'}{path.suffix}")
        try:
            path.replace(backup)
            logger.warning("Expense master %s was written under %s; the agent now uses %s. "
                           "The old file is kept at %s.", path.name, found or "an unknown version",
                           POLICY_VERSION, backup.name)
        except OSError as exc:
            logger.error("Could not set aside the outdated expense master %s: %s", path, exc)
            return path

    path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()

    # Sheet 1: Expense_Mapping
    ws1 = wb.active
    ws1.title = "Expense_Mapping"
    _style_sheet(
        ws1,
        ["Expense Group", "Expense Subgroup", "Allowed", "Description", "Effective From", "Effective To", "Policy Reference"],
        [
            [grp, sub, "YES", instr, "2026-04-01", "", "Desire Policy - Annexure 1"]
            for grp, sub, _doc, _mand, _pay, _bill, instr in ANNEXURE_1_RULES
        ],
    )

    # Sheet 2: Supporting_Requirements
    ws2 = wb.create_sheet("Supporting_Requirements")
    _style_sheet(
        ws2,
        ["Expense Group", "Expense Subgroup", "Required Document Type", "Mandatory", "Payment Proof Required", "Bill Required", "Additional Instructions"],
        [
            [grp, sub, doc, "YES" if mand else "NO", "YES" if pay else "NO", "YES" if bill else "NO", instr]
            for grp, sub, doc, mand, pay, bill, instr in ANNEXURE_1_RULES
        ],
    )

    # Sheet 3: Employee_Project_Mapping (Pending HR/Finance export population)
    ws3 = wb.create_sheet("Employee_Project_Mapping")
    _style_sheet(
        ws3,
        ["Employee ID", "Employee Name", "Project Name", "Active", "Valid From", "Valid To"],
        [],
    )
    ws3["H1"] = "STATUS"
    ws3["I1"] = "PENDING_FINANCE_POPULATION: Add approved Employee-Project rows; until populated, employee/project master check runs in advisory mode."

    # Sheet 4: Expense_Limits
    ws4 = wb.create_sheet("Expense_Limits")
    _style_sheet(
        ws4,
        ["Expense Group", "Expense Subgroup", "Maximum Allowed Amount", "Limit Basis", "Employee Category", "Effective From", "Effective To"],
        [
            ["ALL", "ALL", 500, "SELF_DECLARATION_MAX", "All Employees", "2026-04-01", ""],
            ["ALL", "ALL", 2000, "CASH_PAYMENT_MAX", "All Employees", "2026-04-01", ""],
            ["ALL", "ALL", 2000, "TIER_1_TL_VERBAL_HOD_POST", "All Employees", "2026-04-01", ""],
            ["ALL", "ALL", 5000, "INVOICE_NO_PAYMENT_PROOF_MAX", "All Employees", "2026-04-01", ""],
            ["ALL", "ALL", 10000, "TIER_2_TL_WRITTEN_HOD_POST", "All Employees", "2026-04-01", ""],
            ["ALL", "ALL", 100000, "VOUCHER_AND_LINE_MAX", "All Employees", "2026-04-01", ""],
        ],
    )

    # Sheet 5: Date_Rules
    ws5 = wb.create_sheet("Date_Rules")
    _style_sheet(
        ws5,
        ["Expense Group", "Expense Subgroup", "Maximum Claim Delay", "Allowed Date Difference", "Other Restrictions"],
        [
            [
                "ALL",
                "ALL",
                7,
                7,
                "Backdated voucher max 7 days without HOD+COO+Accounts HOD email approval. APR-FEB <=20th submit by 1st next month; MAR <=20th by 1st Apr, 21-31 Mar by 7th Apr; 15-day approval TAT.",
            ]
        ],
    )

    # Sheet 6: Amount_Rules
    ws6 = wb.create_sheet("Amount_Rules")
    _style_sheet(
        ws6,
        ["Amount Comparison Basis", "GST Treatment", "Rounding Tolerance", "Partial Payment Allowed", "Split Payment Allowed", "Additional Rules"],
        [
            [
                "Amt (ERP Amount Including Tax)",
                "If GST component exists, company GSTN and valid GST tax invoice are mandatory; otherwise GST component is not reimbursable.",
                1.0,
                "PENDING_FINANCE_CONFIRMATION",
                "NO",
                "Note 4: No expense breakup allowed except due to change of project or expense head. Rounding tolerance 1.0 INR pending final Finance sign-off. Strict Employee Master = NO until Sheet 3 populated.",
            ]
        ],
    )

    # Sheet 7: Policy_Versions
    ws7 = wb.create_sheet("Policy_Versions")
    _style_sheet(
        ws7,
        ["Policy Version", "Effective Date", "Approved By", "Source Document", "Notes"],
        [
            [
                POLICY_VERSION,
                "2026-04-01",
                "Saurabh Gupta (PD), Suraj Khandelwal (PD), Honey Gupta (PD), Dharmesh Khandelwal (PD), Anushree Dadhich (HOD HR), Manoj Kumar Jadam (HOD MMC), Shakti Singh Nathawat (HOD Admin)",
                "Desire Energy Solutions Pvt. Ltd. Expense Voucher Policy (Word Document)",
                "Populated from official policy + Annexures 1 & 2. Pending Finance confirmation: Employee_Project_Mapping master list, exact rounding tolerance, and partial payment policy.",
            ]
        ],
    )

    # Sheet 8: Team_Responsibility_Matrix (Annexure 2)
    ws8 = wb.create_sheet("Team_Responsibility_Matrix")
    _style_sheet(
        ws8,
        ["Team Category", "Expense Group", "Permitted Scope"],
        [[team, grp, scope] for team, grp, scope in ANNEXURE_2_TEAM_MATRIX],
    )

    wb.save(path)
    return path


def load_expense_rules(path: Path) -> ExpenseRules:
    """Load rules from Expense_Rules_Master.xlsx (creating it first if missing)."""
    if not path.exists():
        create_master_rules_workbook(path)

    wb = openpyxl.load_workbook(path, data_only=True)
    rules = ExpenseRules()

    if "Policy_Versions" in wb.sheetnames:
        ws = wb["Policy_Versions"]
        rows = list(ws.iter_rows(min_row=2, values_only=True))
        valid_rows = [r for r in rows if r and r[0]]
        if valid_rows:
            rules.policy_version = str(valid_rows[-1][0]).strip()

    if "Expense_Mapping" in wb.sheetnames:
        ws = wb["Expense_Mapping"]
        for row in ws.iter_rows(min_row=2, values_only=True):
            if not row or not row[0]:
                continue
            grp = normalize_label(str(row[0]))
            sub = normalize_label(str(row[1] or ""))
            allowed = str(row[2] or "YES").strip().upper() in {"YES", "TRUE", "1"}
            rules.allowed_mappings[(grp, sub)] = allowed
            if allowed:
                rules.allowed_groups.add(grp)

    if "Supporting_Requirements" in wb.sheetnames:
        ws = wb["Supporting_Requirements"]
        for row in ws.iter_rows(min_row=2, values_only=True):
            if not row or not row[0]:
                continue
            grp_raw = str(row[0]).strip()
            sub_raw = str(row[1] or "").strip()
            req = SupportingRequirement(
                expense_group=grp_raw,
                expense_subgroup=sub_raw,
                required_document_type=str(row[2] or "").strip(),
                mandatory=str(row[3] or "YES").strip().upper() in {"YES", "TRUE", "1"},
                payment_proof_required=str(row[4] or "NO").strip().upper() in {"YES", "TRUE", "1"},
                bill_required=str(row[5] or "YES").strip().upper() in {"YES", "TRUE", "1"},
                additional_instructions=str(row[6] or "").strip(),
            )
            rules.supporting_requirements[(normalize_label(grp_raw), normalize_label(sub_raw))] = req

    if "Employee_Project_Mapping" in wb.sheetnames:
        ws = wb["Employee_Project_Mapping"]
        for row in ws.iter_rows(min_row=2, values_only=True):
            if not row or (not row[0] and not row[1]):
                continue
            rules.employee_projects.append(
                {
                    "employee_id": str(row[0] or "").strip(),
                    "employee_name": str(row[1] or "").strip(),
                    "project_name": str(row[2] or "").strip(),
                    "active": str(row[3] or "YES").strip().upper(),
                    "valid_from": str(row[4] or "").strip(),
                    "valid_to": str(row[5] or "").strip(),
                }
            )
        rules.strict_employee_project_master = len(rules.employee_projects) > 0

    if "Expense_Limits" in wb.sheetnames:
        ws = wb["Expense_Limits"]
        for row in ws.iter_rows(min_row=2, values_only=True):
            if not row or row[2] is None:
                continue
            basis = str(row[3] or "").strip().upper()
            amt = float(row[2])
            if basis == "SELF_DECLARATION_MAX":
                rules.self_declaration_max = amt
            elif basis == "CASH_PAYMENT_MAX":
                rules.max_cash_payment = amt
            elif basis == "INVOICE_NO_PAYMENT_PROOF_MAX":
                rules.invoice_without_payment_proof_max = amt
            elif basis == "VOUCHER_AND_LINE_MAX":
                rules.max_voucher_amount = amt

    if "Date_Rules" in wb.sheetnames:
        ws = wb["Date_Rules"]
        for row in ws.iter_rows(min_row=2, values_only=True):
            if not row or not row[0]:
                continue
            if row[2] is not None:
                rules.max_claim_delay_days = int(row[2])
            if row[3] is not None:
                rules.allowed_date_diff_days = int(row[3])
            break

    if "Amount_Rules" in wb.sheetnames:
        ws = wb["Amount_Rules"]
        for row in ws.iter_rows(min_row=2, values_only=True):
            if not row or not row[0]:
                continue
            rules.amount_comparison_basis = str(row[0]).strip()
            rules.gst_treatment = str(row[1] or rules.gst_treatment).strip()
            if row[2] is not None:
                rules.rounding_tolerance = float(row[2])
            rules.partial_payment_allowed = str(row[3] or "").strip().upper() in {"YES", "TRUE", "1"}
            rules.split_payment_allowed = str(row[4] or "").strip().upper() in {"YES", "TRUE", "1"}
            break

    if "Team_Responsibility_Matrix" in wb.sheetnames:
        ws = wb["Team_Responsibility_Matrix"]
        for row in ws.iter_rows(min_row=2, values_only=True):
            if not row or not row[0] or not row[1]:
                continue
            team = normalize_label(str(row[0]))
            grp = normalize_label(str(row[1]))
            rules.team_allowed_groups.setdefault(team, set()).add(grp)

    return rules
