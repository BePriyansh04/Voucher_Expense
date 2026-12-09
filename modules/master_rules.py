"""Create and load Desire Energy's configurable Expense_Rules_Master.xlsx workbook."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter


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


# Official Annexure 1 mapping from Desire Energy Solutions Pvt. Ltd. Expense Voucher Policy
ANNEXURE_1_RULES: list[tuple[str, str, str, bool, bool, bool, str]] = [
    # (Expense Group, Expense Subgroup, Required Document Type, Mandatory, Payment Proof Req, Bill Req, Additional Instructions)
    ("Annual Certification Charges", "Annual Certification Charges", "Form copy + Payment Proof", True, True, True, "Form copy and payment proof required."),
    ("Annual Certification Charges", "Annual DSC Charges", "Form copy + Payment Proof", True, True, True, "Form copy and payment proof required."),
    ("Consumable Material Expense", "Material Used at site Expense", "Invoice + Payment Proof + Material Details", True, True, True, "Material Details (Item Description, Qty, Rate, Value) required; Invoice <= 5000 sealed/signed exempts payment proof."),
    ("Consumable Material Expense", "Tools & Equipment", "Invoice + Payment Proof + Material Details", True, True, True, "Material Details (Item Description, Qty, Rate, Value) required; Invoice <= 5000 sealed/signed exempts payment proof."),
    ("Festival Expense", "Festival Expense", "Invoice + Payment Proof", True, True, True, "Admin/HO scope; Invoice <= 5000 sealed/signed exempts payment proof."),
    ("Food & Facility Expense", "Refreshment Expense", "Invoice / Cash Voucher + Payment Proof", True, False, True, "Cash Voucher with PM sign (Purpose, No of People, Location) / Invoice / UPI."),
    ("Food & Facility Expense", "On site Food Expense", "Invoice / Cash Voucher + Payment Proof", True, False, True, "Cash Voucher with PM sign (Purpose, No of People, Location) / Invoice / UPI."),
    ("Food & Facility Expense", "Daily Food Exp. (Vegetable, Grocery & etc.)", "Invoice / Cash Voucher + Payment Proof", True, False, True, "Cash Voucher with PM sign (Purpose, No of People, Location) / Invoice / UPI."),
    ("Food & Facility Expense", "Utensil, Gas, Crockery, Cooking & etc. Expense", "Invoice / Cash Voucher + Payment Proof", True, False, True, "Cash Voucher with PM sign (Purpose, No of People, Location) / Invoice / UPI."),
    ("Guest House Facility", "Water Expense", "Invoice / Cash Voucher + Payment Proof", True, False, True, "Invoice + Payment Proof or Cash Voucher with full details (Name, Contact No)."),
    ("Guest House Facility", "Guest house Cleaning Expense", "Invoice / Cash Voucher + Payment Proof", True, False, True, "Invoice + Payment Proof or Cash Voucher with full details (Name, Contact No)."),
    ("Guest House Facility", "Guest House Repair & Maintenance", "Invoice / Cash Voucher + Payment Proof", True, False, True, "Invoice + Payment Proof or Cash Voucher with full details (Name, Contact No)."),
    ("Guest House Facility", "Guest House Setup Expense", "Invoice / Cash Voucher + Payment Proof", True, False, True, "Invoice + Payment Proof or Cash Voucher with full details (Name, Contact No)."),
    ("Insurance Vehicle", "Vehicle Insurance", "Policy Copy cum Invoice + Payment Proof", True, True, True, "Policy Copy cum Invoice and Payment Proof required."),
    ("Legal Agreements & Documentation Charges", "All Agreements Charges", "Agreement Copy + Payment Proof / Cash Voucher", True, False, True, "Agreement Copy + Payment Proof or Cash Voucher with Name & Contact No."),
    ("Legal Agreements & Documentation Charges", "Stamp Duty Charge", "Agreement Copy + Payment Proof / Cash Voucher", True, False, True, "Agreement Copy + Payment Proof or Cash Voucher with Name & Contact No."),
    ("Loading & Unloading Charges", "Loading & Unloading Charges", "Purchase Invoice / Delivery Challan / E-way Bill & LR Copy + GPS Photo + Cash Voucher", True, False, True, "GPS Photo (front & back with material); Approval from TL/Project Team/HOD if > Rs.2000; Payment Proof if > Rs.2000."),
    ("Membership/Entrance and subscription Charge", "Membership/Entrance and subscription Charge", "Invoice / Receipt & Payment Proof + HOD Approval", True, True, True, "HOD Approval required."),
    ("Official Tour Expense", "Diesel & Petrol Expense", "Original Invoice with Vehicle No + Log Book + Payment Proof", True, True, True, "Original Invoice with Vehicle No, Log Book, Payment Proof."),
    ("Official Tour Expense", "Fastag/ Toll tax", "Statement of Fastag + Payment Proof", True, True, True, "Statement of Fastag required."),
    ("Official Tour Expense", "Boarding & lodging Expense", "Invoice (Company Name & GST No) + Payment Proof", True, True, True, "Invoice must include Company Name & GST No where GST applies."),
    ("Official Tour Expense", "Taxi / Fare Charge", "Invoice / Receipt + Payment Proof", True, True, True, "Payment Proof and Invoice/Ticket required."),
    ("Official Tour Expense", "Food & beverage Expense", "Invoice (Company Name & GST No) + Payment Proof", True, True, True, "Invoice with Company Name & GST No + Payment Proof."),
    ("Operation & Maintenance", "Site Maintenance Repair Expense", "Invoice / Payment Proof + GPS Photo + Cash Voucher", True, False, True, "Invoice/Payment Proof (or both), GPS Photo, Cash Voucher with Reason, Name, Sign & Contact No."),
    ("Operation & Maintenance", "Plant & Machinery Repair Expense", "Invoice / Payment Proof + GPS Photo + Cash Voucher", True, False, True, "Invoice/Payment Proof (or both), GPS Photo, Cash Voucher with Reason, Name, Sign & Contact No."),
    ("Operation & Maintenance", "Loaring /Unloaring of Pump Motor In Tubewell", "Invoice / Payment Proof + GPS Photo + Cash Voucher", True, False, True, "Invoice/Payment Proof (or both), GPS Photo, Cash Voucher with Reason, Name, Sign & Contact No."),
    ("Operation & Maintenance", "Wages & labour hiring charge", "Invoice / Payment Proof + GPS Photo + Cash Voucher", True, False, True, "Invoice/Payment Proof (or both), GPS Photo, Cash Voucher with Reason, Name, Sign & Contact No."),
    ("Other Expense", "News Paper Expense", "Invoice + Payment Proof", True, True, True, "Pre-Approval from HOD / PD where applicable."),
    ("Other Expense", "First Aid Expense", "Invoice + Payment Proof", True, True, True, "Pre-Approval from HOD / PD where applicable."),
    ("Other Expense", "Other Exp. Project", "Invoice + Payment Proof + Pre-Approval from HOD/PD", True, True, True, "Pre-Approval from HOD / PD mandatory."),
    ("PMC Expense", "Loading/Unloading Charges", "Purchase Invoice / Delivery Challan / E-way Bill & LR Copy + GPS Photo + Cash Voucher", True, False, True, "Approval from TL/HOD if > Rs.2000; Payment Proof (UPI etc.) if > Rs.2000."),
    ("PMC Expense", "Loading/Unloading Charges Internal Stock Transfer", "Purchase Invoice / Delivery Challan / E-way Bill & LR Copy + GPS Photo + Cash Voucher", True, False, True, "Approval from TL/HOD if > Rs.2000; Payment Proof if > Rs.2000."),
    ("PMC Expense", "Freight & Transportation", "Purchase Invoice / Delivery Challan / E-way Bill & LR Copy + GPS Photo + Cash Voucher", True, False, True, "Approval from TL/HOD if > Rs.2000; Payment Proof if > Rs.2000."),
    ("PMC Expense", "Freight & Transportation Internal Stock Transfer", "Purchase Invoice / Delivery Challan / E-way Bill & LR Copy + GPS Photo + Cash Voucher", True, False, True, "Approval from TL/HOD if > Rs.2000; Payment Proof if > Rs.2000."),
    ("PMC Expense", "Insurance Expense", "Policy Copy / Invoice + Payment Proof", True, True, True, "Approval from TL/HOD if > Rs.2000."),
    ("Power & Fuel Expense", "Diesel & Petrol Expense", "Invoice & Payment Proof", True, True, True, "Machine Fuel expenses like DG set etc."),
    ("Printing & Stationary Expense", "Courier Expense", "Invoice with Company Name & GST No + Payment Proof", True, True, True, "Company Name & GST No required on GST invoice."),
    ("Printing & Stationary Expense", "Printing & Stationary Expense", "Invoice with Company Name & GST No + Payment Proof", True, True, True, "Company Name & GST No required on GST invoice."),
    ("Pure Agent Expense", "Repair & Maintenance Vehicle", "Invoice (Company Name & GST No) + Payment Proof + GPS Photo + Policy Copy", True, True, True, "For GA Infra owned vehicle; respective Company Name & GST No required."),
    ("Pure Agent Expense", "Insurance Expense", "Invoice (Company Name & GST No) + Payment Proof + Policy Copy", True, True, True, "For GA Infra owned vehicle."),
    ("Pure Agent Expense", "Tyre Replace", "Invoice (Company Name & GST No) + Payment Proof + GPS Photo + Policy Copy", True, True, True, "For GA Infra owned vehicle."),
    ("Repair & Maintenance -Computer & Accessories", "Repair & Maintenance -Computer & Accessories", "Invoice & Payment Proof + IT Department Approval", True, True, True, "IT Department Approval required."),
    ("Repair & Maintenance Other", "Ro Repair Expense", "Invoice + Payment Proof", True, True, True, "Approval from TL/HOD if > Rs.2000."),
    ("Repair & Maintenance Other", "Office Facility Expense", "Invoice + Payment Proof", True, True, True, "Approval from TL/HOD if > Rs.2000."),
    ("Repair & Maintenance Other", "AC Repair Maintenance", "Invoice + Payment Proof", True, True, True, "Approval from TL/HOD if > Rs.2000."),
    ("Repair & Maintenance Vehicle", "Repair & Maintenance Vehicle Expense", "Invoice (Company Name & GST No) & Payment Proof + Admin Pre-Approval", True, True, True, "Pre-Approval from Admin Department required."),
    ("Repair & Maintenance Vehicle", "Tyre & Accessories Replacement Exp.", "Invoice (Company Name & GST No) & Payment Proof + Admin Pre-Approval", True, True, True, "Pre-Approval from Admin Department required."),
    ("Rewards & Recognition", "Kaizen Rewards", "Invoice & Payment Proof + HR Approval", True, True, True, "Approval from HR Department required."),
    ("Rewards & Recognition", "Miscellaneous Rewards", "Invoice & Payment Proof + HR Approval", True, True, True, "Approval from HR Department required."),
    ("Software Subscription and Renewal Charges", "Software Subscription and Renewal Charges", "Invoice & Payment Proof + HOD Approval", True, True, True, "HOD Approval required."),
    ("Staff Welfare Expense", "Birthday celebrations Expense", "Invoice (Company Name & GST No) + Payment Proof + HOD Approval", True, True, True, "HOD Approval required."),
    ("Staff Welfare Expense", "Department Treat", "Invoice (Company Name & GST No) + Payment Proof + HOD Approval", True, True, True, "HOD Approval required."),
    ("Stock Insurance Expense", "Stock At Godown Insurance", "Policy copy cum Invoice + Payment Proof", True, True, True, "Policy copy cum Invoice + Payment Proof."),
    ("Stock Insurance Expense", "Stock In Transit Insurance", "Policy copy cum Invoice + Payment Proof", True, True, True, "Policy copy cum Invoice + Payment Proof."),
    ("Telephone & Mobile Expense", "Mobile Bill", "Invoice / Bill copy + Payment Proof", True, True, True, "Invoice/Bill copy + Payment Proof."),
    ("Telephone & Mobile Expense", "Internet Bill", "Invoice / Bill copy + Payment Proof", True, True, True, "Invoice/Bill copy + Payment Proof."),
    ("Testing Expense", "Testing At Site", "Invoice (Company Name & GST No) + Payment Proof + PD Approval", True, True, True, "PD Approval required."),
    ("Testing Expense", "Testing Fees to Govt.", "Invoice / Govt Receipt + Payment Proof + PD Approval", True, True, True, "PD Approval required."),
    ("Training & Development", "Training & Development", "Invoice & Payment Proof", True, True, True, "Invoice & Payment Proof."),
    ("Transportation Freight & Cartage", "Transportation Freight & Cartage", "Purchase Invoice / Delivery Challan / E-way Bill & LR Copy + GPS Photo + Cash Voucher + Payment Proof", True, True, True, "Approval from TL/HOD if > Rs.2000."),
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

    policy_version: str = "v1.0-Desire-Approved"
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


def create_master_rules_workbook(path: Path, overwrite: bool = False) -> Path:
    """Generate master/Expense_Rules_Master.xlsx from Desire Energy's official policy."""
    if path.exists() and not overwrite:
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
                "v1.0-Desire-Approved",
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
