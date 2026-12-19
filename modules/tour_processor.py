"""Turn a Tour Expense voucher into checkable lines.

A tour row in iERP carries several amounts at once (fare/fuel, auto, lodging,
DA, food, other). Each needs different evidence and a different TA/DA rule, so
every non-zero amount becomes its own NormalizedVoucherLine under expense
group "Tour Expense" with a subgroup naming the component. Line numbers are
row*10 + component, e.g. row 2 lodging = 23, so they stay stable between runs.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
import re
from typing import Any

from erp.fetch_tour_vouchers import TourLine, TourVoucherRecord
from modules.data_processor import NormalizedVoucherLine, _infer_workflow_and_payment_status
from modules.tada_rules import TOUR_GROUP, TADARules, is_local_cab, lookup_vehicle_rate

TOUR_KIND = "Tour Expense"

# component key -> (slot for line_no, subgroup)
COMPONENTS: dict[str, tuple[int, str]] = {
    "personal_vehicle": (1, "Personal Vehicle (per km)"),
    "company_vehicle": (1, "Company / Rental Vehicle"),
    "public_fare": (1, "Public Transport Fare"),
    "auto_cash": (2, "Local Auto Charges (up to Rs 200)"),
    "auto_upi": (2, "Local Auto Charges (Rs 200-500)"),
    "lodging": (3, "Lodging"),
    "daily_allowance": (4, "Daily Allowance"),
    "food": (5, "Food Expenses"),
    "other": (6, "Other Expenses"),
}


def _month_key(date_s: str) -> str:
    """"04-Dec-2026" -> "Dec-2026". An unparsable date keeps its own key rather
    than joining every other date in one bucket."""
    parts = (date_s or "").strip().split("-")
    return "-".join(parts[1:]) if len(parts) >= 3 else (date_s or "").strip()


def _parse_dt(date_s: str, time_s: str) -> datetime | None:
    for fmt in ("%d-%b-%Y %I:%M %p", "%d-%b-%Y %H:%M", "%d-%m-%Y %I:%M %p"):
        try:
            return datetime.strptime(f"{date_s.strip()} {time_s.strip()}", fmt)
        except ValueError:
            continue
    return None


def tour_duration_hours(lines: list[TourLine]) -> float | None:
    """From the earliest start to the latest end across all rows (end before
    start on the same row means it ran past midnight)."""
    starts, ends = [], []
    for li in lines:
        s, e = _parse_dt(li.visit_date, li.start_time), _parse_dt(li.visit_date, li.end_time)
        if s is None or e is None:
            continue
        if e < s:
            e += timedelta(days=1)
        starts.append(s)
        ends.append(e)
    if not starts:
        return None
    return round((max(ends) - min(starts)).total_seconds() / 3600, 2)


def _fare_component(record: TourVoucherRecord, li: TourLine) -> str:
    vtype = (record.tour_voucher_type or "").lower()
    by = (li.traveling_by or "").lower()
    if "company" in vtype or "rental" in vtype:
        return "company_vehicle"
    if is_local_cab(by) and "personal" not in by:
        return "public_fare"
    if (
        "personal" in vtype
        or by.startswith("personal")
        or li.total_reading_km > 0
        or re.search(r"\b(bike|scooter|scooty|motor ?cycle|two ?wheeler|2 ?wheeler)\b", by)
    ):
        return "personal_vehicle"
    return "public_fare"


def normalize_tour_record(record: TourVoucherRecord, tada: TADARules) -> list[NormalizedVoucherLine]:
    payment_status, workflow_status, updated_on = _infer_workflow_and_payment_status(record)
    voucher_date = record.submission_date or record.created_on or record.voucher_date or record.from_date
    hours = tour_duration_hours(record.tour_lines)

    # Per-date totals: lodging and DA caps are per day, across all rows of that day.
    per_date: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for li in record.tour_lines:
        d = per_date[li.visit_date]
        d["lodging"] += li.lodging
        d["daily_allowance"] += li.daily_allowance
        d["food"] += li.food_expenses
        d["auto"] += li.auto_charges

    # Check point 5 caps auto at Rs 1,000 for a month, not for a day, so the
    # month's total has to travel with the line - a voucher spanning a month
    # end holds two of them.
    per_month: dict[str, float] = defaultdict(float)
    for li in record.tour_lines:
        if li.auto_charges > 0:
            per_month[_month_key(li.visit_date)] += li.auto_charges

    voucher_ctx: dict[str, Any] = {
        "tour_voucher_type": record.tour_voucher_type,
        "voucher_category": record.voucher_category,
        "designation": record.designation,
        "grade": record.grade,
        "from_date": record.from_date,
        "to_date": record.to_date,
        "total_days": record.total_days,
        "tour_hours": hours,
        "with_whom": record.with_whom,
        "expense_remarks": record.expense_remarks,
        "supporting_doc_remark": record.supporting_doc_remark,
        "self_declaration": record.self_declaration,
        "per_date": {k: dict(v) for k, v in per_date.items()},
        "per_month_auto": dict(per_month),
    }

    out: list[NormalizedVoucherLine] = []

    def add(li: TourLine | None, key: str, amount: float) -> None:
        slot, subgroup = COMPONENTS[key]
        row = li.line_no if li else 0
        tour = dict(voucher_ctx)
        if li is not None:
            is_cab = is_local_cab(li.traveling_by)
            master_allowed: float | None = None
            if key in ("personal_vehicle", "public_fare") and not is_cab and tada is not None:
                _, master_allowed = lookup_vehicle_rate(li.from_place, li.to_place, li.traveling_by, tada)
                if master_allowed is None and key == "personal_vehicle" and li.total_reading_km > 0:
                    veh = (li.traveling_by or "").lower()
                    if re.search(r"bike|scooter|scooty|motor ?cycle|two ?wheeler|2 ?wheeler", veh):
                        master_allowed = round(li.total_reading_km * tada.s("two_wheeler_rate_per_km"), 2)
                    elif re.search(r"car|four ?wheeler|4 ?wheeler|jeep|suv", veh):
                        master_allowed = round(li.total_reading_km * tada.s("four_wheeler_rate_per_km"), 2)
            tour.update(
                {
                    "component": key,
                    "row": li.line_no,
                    "visit_date": li.visit_date,
                    "city_type": li.city_type,
                    "from_place": li.from_place,
                    "to_place": li.to_place,
                    "start_time": li.start_time,
                    "end_time": li.end_time,
                    "night_halt": li.night_halt,
                    "traveling_by": li.traveling_by,
                    "km": li.total_reading_km,
                    "is_cab": is_cab,
                    "master_allowed_amount": master_allowed,
                }
            )
        trip = f"{li.from_place} -> {li.to_place}; {li.traveling_by}".strip("; ") if li else ""
        line = NormalizedVoucherLine(
            voucher_id=record.voucher_id,
            line_no=row * 10 + slot,
            voucher_no=record.voucher_no,
            employee_id=record.employee_id,
            employee_name=record.employee_name,
            project_name=record.project_name,
            voucher_date=voucher_date,
            submission_date=record.submission_date,
            line_date=(li.visit_date if li else "") or record.from_date or voucher_date,
            expense_group=TOUR_GROUP,
            expense_subgroup=subgroup,
            amt_before_gst=amount,
            cgst_per=0.0, sgst_per=0.0, igst_per=0.0,
            cgst_amt=0.0, sgst_amt=0.0, igst_amt=0.0,
            amount_including_tax=amount,
            voucher_total_amount=record.total_amount,
            payment_status=payment_status,
            erp_workflow_status=record.status or workflow_status,
            remarks=" | ".join(x for x in (trip, record.expense_remarks) if x),
            supporting_doc_submitted="Self declaration" if record.self_declaration else "",
            erp_updated_on=updated_on,
            supporting_docs_url=record.view_upload_files_url,
            voucher_url=record.source_url,
            voucher_kind=TOUR_KIND,
            tour=tour,
        )
        line.source_hash = line.compute_source_hash()
        out.append(line)

    for li in record.tour_lines:
        if li.fare_amount > 0:
            add(li, _fare_component(record, li), li.fare_amount)
        if li.auto_charges > 0:
            key = "auto_cash" if li.auto_charges <= tada.s("auto_cash_voucher_max") else "auto_upi"
            add(li, key, li.auto_charges)
        if li.lodging > 0:
            add(li, "lodging", li.lodging)
        if li.daily_allowance > 0:
            add(li, "daily_allowance", li.daily_allowance)
        if li.food_expenses > 0:
            add(li, "food", li.food_expenses)
        if li.other_expenses > 0:
            add(li, "other", li.other_expenses)

    if not out:
        # Retrieval failed or the voucher has no amounts: keep one line so the
        # voucher still appears in the report (as SUSPECT, never silently dropped).
        fallback = NormalizedVoucherLine(
            voucher_id=record.voucher_id, line_no=0, voucher_no=record.voucher_no,
            employee_id=record.employee_id, employee_name=record.employee_name,
            project_name=record.project_name, voucher_date=voucher_date,
            submission_date=record.submission_date, line_date=record.from_date or voucher_date,
            expense_group=TOUR_GROUP, expense_subgroup="", amt_before_gst=record.total_amount,
            cgst_per=0.0, sgst_per=0.0, igst_per=0.0, cgst_amt=0.0, sgst_amt=0.0, igst_amt=0.0,
            amount_including_tax=record.total_amount, voucher_total_amount=record.total_amount,
            payment_status=payment_status, erp_workflow_status=record.status or workflow_status,
            remarks=record.expense_remarks, supporting_doc_submitted="", erp_updated_on=updated_on,
            supporting_docs_url=record.view_upload_files_url, voucher_url=record.source_url,
            voucher_kind=TOUR_KIND, tour=dict(voucher_ctx, component="unknown"),
        )
        fallback.source_hash = fallback.compute_source_hash()
        out.append(fallback)
    return out
