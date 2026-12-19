"""Tour Expense vouchers: iERP parsing, normalisation and the TA/DA Policy check (I).

The HTML below copies the structure and control IDs of the live
WklyTourDetailTabulars.aspx / WklyTourDetailTabular.aspx pages (inspected on
05-Dec-2026); names and amounts are made up.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from erp.fetch_tour_vouchers import TourLine, TourVoucherRecord, parse_tour_detail_html, parse_tour_list_html
from modules.ai_verifier import AnalyzedAttachment, VoucherEvidenceBundle
from modules.data_processor import NormalizedVoucherLine
from modules.decision_engine import decide_voucher_line
from modules.master_rules import create_master_rules_workbook, load_expense_rules
from modules.tada_rules import (
    create_tada_workbook,
    designation_band,
    load_tada_rules,
    register_tour_rules,
    travel_class,
)
from modules.tour_checks import check_tada
from modules.tour_processor import normalize_tour_record, tour_duration_hours
from modules.voucher_validator import validate_voucher_line

P = "ctl00_ContentPlaceHolder1_"

LIST_HTML = f"""<table id="{P}gdvEmps"><tr>
<th></th><th>Print</th><th></th><th>Emp Name</th><th>No</th><th>Submission Date</th><th>From Date</th>
<th>Dept Name</th><th>Designation</th><th>Created On</th><th>Status</th><th>Status Date</th>
<th>Voucher Type</th><th>Tour Amount</th><th>DA Amount</th><th>Total Amount</th><th>Voucher Category</th><th></th><th></th></tr>
<tr><td><input type="checkbox"/></td><td>Tour Print</td><td>Voucher Print</td>
<td><a href="WklyTourDetailTabular.aspx?WklyTourDetailId=aaaa-1111">Test Person</a></td>
<td>CPV/9001/26-27</td><td>05-Dec-2026</td><td>04-Dec-2026</td><td>Lucknow Office</td><td>Assistant Manager</td>
<td>04-Dec-2026</td><td>Send</td><td>05-Dec-2026</td><td>Personal Vehicle</td><td>73.70</td><td>0.00</td><td>73.70</td>
<td>Manual</td><td><a href="../General/VoucherHistoryDetails.aspx?VoucherId=aaaa-1111">View History</a></td><td></td></tr>
</table>"""


def _detail_html(vtype="Personal Vehicle", designation="Assistant Manager", rows=None, remarks="") -> str:
    rows = rows or [dict(date="04-Dec-2026", city="B", frm="Lucknow office", to="SWSM", st="02:25 PM", et="04:25 PM",
                         halt=False, vehicle="personal bike", km="22", fare="73.7")]
    trs = []
    for i, r in enumerate(rows, start=2):
        c = f"{P}gdvTourExpenLns_ctl{i:02d}_"
        veh = (f'<select id="{c}ddlCmnyVehicle"><option>&lt;Select&gt;</option><option selected="selected">{r["vehicle"]}</option></select>'
               if vtype == "Personal Vehicle" else f'<input id="{c}txtTravellingBy" value="{r.get("vehicle", "")}"/>')
        trs.append(
            f"""<tr><td><input type="hidden" id="{c}hfExpenseId" value="x"/>{i - 1}</td>
<td><input id="{c}txtVisitDate" value="{r['date']}"/></td>
<td><select id="{c}ddlCityType"><option>Select</option><option {'selected="selected"' if r['city'] else ''}>{r['city'] or 'A'}</option></select></td>
<td><input id="{c}txtFromPlace" value="{r['frm']}"/></td><td><input id="{c}txtToPlace" value="{r['to']}"/></td>
<td><input id="{c}txtExpenseStartTime" value="{r['st']}"/></td><td><input id="{c}txtExpenseEndTime" value="{r['et']}"/></td>
<td><input type="checkbox" id="{c}rdoYes" {'checked="checked"' if r['halt'] else ''}/></td><td>{veh}</td>
<td><input id="{c}txtTotalReading" value="{r.get('km', '')}"/></td><td><input id="{c}txtFareAmount" value="{r.get('fare', '')}"/></td>
<td><input id="{c}txtAutoCharges" value="{r.get('auto', '')}"/></td><td><input id="{c}txtLodging" value="{r.get('lodging', '')}"/></td>
<td><input id="{c}txtDailyAllowance" value="{r.get('da', '0')}"/></td><td><input id="{c}txtFoodExpenses" value="{r.get('food', '')}"/></td>
<td><input id="{c}txtOtherExpenses" value="{r.get('other', '')}"/></td><td><input id="{c}txtLineWiseTotal" value=""/></td><td>Remove</td></tr>"""
        )
    return f"""<html><body>
<select id="{P}ddlVoucherTypes"><option>&lt;Select&gt;</option><option selected="selected">{vtype}</option></select>
<input id="{P}txtName" value="Test Person"/><input type="hidden" id="{P}hfEmpId" value="1477"/>
<input id="{P}txtGrade" value=""/><input id="{P}txtDesignation" value="{designation}"/>
<select id="{P}ddlDeptId"><option selected="selected">Lucknow Office</option></select>
<select id="{P}ddlFromDt"><option selected="selected">{rows[0]['date']}</option></select>
<select id="{P}ddlToDt"><option selected="selected">{rows[-1]['date']}</option></select>
<input id="{P}txtTotalDays" value="{len({r['date'] for r in rows})}"/><input id="{P}txtdt" value="05-Dec-2026"/>
<input id="{P}txtVoucherNo" value="CPV/9001/26-27"/><input id="{P}txtWithWhom" value=""/>
<span id="{P}lblDisplayTotalExpense">73.7</span>
<table id="{P}gdvTourExpenLns"><tr><th>No.</th><th>Date</th></tr>{''.join(trs)}</table>
<textarea id="{P}txtExpenseRemarks">{remarks}</textarea>
<a id="{P}hlViewUploadedFiles" href="javascript:void(window.open('ViewUploadedFiles.aspx?recordId=aaaa-1111&amp;parent=WklyTourDetailTabular.aspx'))">v</a>
<table id="{P}gdvVoucherDetails"><tr><th>Ln. No.</th></tr>
<tr><td>1</td><td>Tour</td><td>Voucher Send</td><td>Open</td><td>04-12-2026 17:55</td><td>Test</td><td></td><td>04-12-2026</td><td>04-12-2026</td></tr></table>
</body></html>"""


URL = "https://ierp.desireenergy.in/DesireIERP/General/WklyTourDetailTabular.aspx?WklyTourDetailId=aaaa-1111"


@pytest.fixture()
def rules(tmp_path: Path):
    create_master_rules_workbook(tmp_path / "rules.xlsx")
    r = load_expense_rules(tmp_path / "rules.xlsx")
    register_tour_rules(r, load_tada_rules(tmp_path / "tada.xlsx"))
    return r


def _lines(html: str, rules) -> list[NormalizedVoucherLine]:
    return normalize_tour_record(parse_tour_detail_html(html, "aaaa-1111", source_url=URL), rules.tada)


def _tada(line, rules):
    return check_tada(line, rules.tada)


# ------------------------------------------------------------------ parsing


def test_list_grid_parses_by_header() -> None:
    rows = parse_tour_list_html(LIST_HTML, "https://ierp.desireenergy.in/DesireIERP/General/WklyTourDetailTabulars.aspx")
    assert len(rows) == 1
    r = rows[0]
    assert (r.voucher_id, r.voucher_no, r.employee_name, r.expense_group, r.amount, r.status) == (
        "aaaa-1111", "CPV/9001/26-27", "Test Person", "Personal Vehicle", "73.70", "Send")
    assert r.voucher_url.endswith("WklyTourDetailTabular.aspx?WklyTourDetailId=aaaa-1111")


def test_detail_header_lines_and_files_link() -> None:
    rec = parse_tour_detail_html(_detail_html(), "aaaa-1111", source_url=URL)
    assert (rec.voucher_no, rec.employee_id, rec.designation, rec.tour_voucher_type) == (
        "CPV/9001/26-27", "1477", "Assistant Manager", "Personal Vehicle")
    assert rec.view_upload_files_url.endswith("ViewUploadedFiles.aspx?recordId=aaaa-1111&parent=WklyTourDetailTabular.aspx")
    li = rec.tour_lines[0]
    assert (li.city_type, li.traveling_by, li.total_reading_km, li.fare_amount) == ("B", "personal bike", 22.0, 73.7)
    assert rec.workflow_history[0].action == "Voucher Send"


# ------------------------------------------------------------ normalisation


def test_each_amount_becomes_its_own_line(rules) -> None:
    html = _detail_html(vtype="Public Vehicle", designation="Executive", rows=[
        dict(date="04-Dec-2026", city="B", frm="Bhilwara", to="Jaipur", st="09:00 AM", et="11:00 PM", halt=True,
             vehicle="Bus", fare="450", auto="150", lodging="1000", da="300", food="", other="40")])
    lines = _lines(html, rules)
    assert [(l.line_no, l.expense_subgroup, l.amount_including_tax) for l in lines] == [
        (11, "Public Transport Fare", 450.0),
        (12, "Local Auto Charges (up to Rs 200)", 150.0),
        (13, "Lodging", 1000.0),
        (14, "Daily Allowance", 300.0),
        (16, "Other Expenses", 40.0),
    ]
    assert all(l.voucher_kind == "Tour Expense" and l.expense_group == "Tour Expense" for l in lines)
    assert lines[0].voucher_date == "05-Dec-2026"  # submission date drives the 7-day check


def test_tour_duration_handles_overnight_rows() -> None:
    rows = [TourLine(1, "04-Dec-2026", start_time="07:55 PM", end_time="10:00 AM")]
    assert tour_duration_hours(rows) == pytest.approx(14.08, abs=0.01)
    rows = [TourLine(1, "04-Dec-2026", start_time="08:00 AM", end_time="10:00 PM"),
            TourLine(2, "05-Dec-2026", start_time="09:00 AM", end_time="09:00 PM")]
    assert tour_duration_hours(rows) == 37.0


def test_cash_line_hash_is_unchanged_by_tour_fields() -> None:
    from dataclasses import asdict

    from database.database import compute_dict_hash

    kw = dict(voucher_id="v", line_no=1, voucher_no="GPV/1", employee_id="1", employee_name="A", project_name="P",
              voucher_date="27-Nov-2026", submission_date="", line_date="26-Nov-2026", expense_group="G",
              expense_subgroup="S", amt_before_gst=1.0, cgst_per=0, sgst_per=0, igst_per=0, cgst_amt=0, sgst_amt=0,
              igst_amt=0, amount_including_tax=1.0, voucher_total_amount=1.0, payment_status="", erp_workflow_status="",
              remarks="", supporting_doc_submitted="", erp_updated_on="")
    line = NormalizedVoucherLine(**kw)
    old_payload = {k: v for k, v in asdict(line).items()
                   if k not in ("source_hash", "supporting_docs_url", "voucher_url", "voucher_kind", "tour")}
    assert line.compute_source_hash() == compute_dict_hash(old_payload)


# --------------------------------------------------------------- TA/DA rules


def test_designation_bands_and_travel_classes() -> None:
    assert designation_band("Assistant Manager") == "dy_asst_manager"
    assert designation_band("Sr. Manager") == "sr_manager"
    assert designation_band("Deputy General Manager") == "dgm_agm"
    assert designation_band("General Manager") == "gm"
    assert designation_band("Manager - Projects") == "manager"
    assert designation_band("Sr. Executive") == "executive"
    assert designation_band("Driver") == "worker"
    assert designation_band("Site Supervisor") is None
    assert travel_class("Flight (IndiGo)") == "air"
    assert travel_class("Train 2A") == "ac12"
    assert travel_class("Train 3AC") == "ac3"
    assert travel_class("Volvo AC bus") == "ac3"
    assert travel_class("Bus") == "basic"
    assert travel_class("Cab") is None


def test_personal_bike_within_rate_passes_and_over_rate_fails(rules) -> None:
    ok = _lines(_detail_html(), rules)[0]  # 22 km x 3.35 = 73.70
    assert _tada(ok, rules).status == "PASS"
    over = _lines(_detail_html(rows=[dict(date="04-Dec-2026", city="B", frm="a", to="b", st="09:00 AM", et="05:00 PM",
                                          halt=False, vehicle="personal bike", km="22", fare="150")]), rules)[0]
    res = _tada(over, rules)
    assert res.status == "FAIL" and "3.35" in res.issues[0]


def test_personal_car_rate_is_ten_per_km(rules) -> None:
    line = _lines(_detail_html(rows=[dict(date="04-Dec-2026", city="C", frm="a", to="b", st="09:00 AM", et="05:00 PM",
                                          halt=False, vehicle="personal car - petrol", km="100", fare="1000")]), rules)[0]
    assert _tada(line, rules).status == "PASS"


def _public(rules, designation="Executive", remarks="", **row):
    base = dict(date="04-Dec-2026", city="B", frm="Lucknow", to="Kanpur", st="08:00 AM", et="09:00 PM", halt=False, vehicle="Bus")
    base.update(row)
    return _lines(_detail_html(vtype="Public Vehicle", designation=designation, rows=[base], remarks=remarks), rules)


def _public_multiday(rules, designation="Executive", remarks="", **row):
    """A genuine >24 h tour (two days), so the FULL DA limit applies rather than half."""
    day1 = dict(date="04-Dec-2026", city="B", frm="Lucknow", to="Kanpur", st="08:00 AM", et="09:00 PM",
                halt=True, vehicle="Bus")
    day1.update(row)
    day2 = dict(date="05-Dec-2026", city="B", frm="Kanpur", to="Lucknow", st="09:00 AM", et="09:00 PM",
                halt=False, vehicle="Bus")
    return _lines(_detail_html(vtype="Public Vehicle", designation=designation, rows=[day1, day2], remarks=remarks), rules)


def test_lodging_over_cap_fails_without_justification_and_is_suspect_with_it(rules) -> None:
    # Executive, category B: 1,100 + 12% GST = 1,232.
    two_days = [dict(date="04-Dec-2026", city="B", frm="Lucknow", to="Kanpur", st="08:00 AM", et="11:00 PM", halt=True,
                     vehicle="Bus", lodging="1800"),
                dict(date="05-Dec-2026", city="B", frm="Kanpur", to="Lucknow", st="09:00 AM", et="09:00 PM", halt=False,
                     vehicle="Bus")]
    line = _lines(_detail_html(vtype="Public Vehicle", designation="Executive", rows=two_days), rules)[0]
    assert line.expense_subgroup == "Lodging"
    res = _tada(line, rules)
    assert res.status == "FAIL" and "1,232.00" in res.issues[0]

    justified = _lines(_detail_html(vtype="Public Vehicle", designation="Executive", rows=two_days,
                                    remarks="No hotel available at limit, approved by HOD on call"), rules)[0]
    assert _tada(justified, rules).status == "SUSPECT"


def test_lodging_within_cap_passes(rules) -> None:
    rows = [dict(date="04-Dec-2026", city="B", frm="Lucknow", to="Kanpur", st="08:00 AM", et="11:00 PM", halt=True,
                 vehicle="Bus", lodging="1200"),
            dict(date="05-Dec-2026", city="B", frm="Kanpur", to="Lucknow", st="09:00 AM", et="09:00 PM", halt=False, vehicle="Bus")]
    line = _lines(_detail_html(vtype="Public Vehicle", designation="Executive", rows=rows), rules)[0]
    assert _tada(line, rules).status == "PASS"


def _pick(lines, subgroup_start):
    return next(l for l in lines if l.expense_subgroup.startswith(subgroup_start))


def test_lodging_on_a_same_day_tour_fails(rules) -> None:
    line = _pick(_public(rules, lodging="900", halt=True), "Lodging")
    res = _tada(line, rules)
    assert res.status == "FAIL" and "24 hours" in res.issues[0]


def test_half_da_for_short_tour(rules) -> None:
    # Executive, B: full DA 400, half 200. Tour 13 h.
    assert _tada(_pick(_public(rules, da="200"), "Daily"), rules).status == "PASS"
    res = _tada(_pick(_public(rules, da="300"), "Daily"), rules)
    assert res.status == "FAIL" and "half DA" in res.issues[0]


def test_food_on_top_of_da_fails(rules) -> None:
    lines = _public(rules, da="150", food="40")
    food = next(l for l in lines if l.expense_subgroup == "Food Expenses")
    res = _tada(food, rules)
    assert res.status == "FAIL" and any("on top of DA" in i for i in res.issues)


def test_air_travel_above_entitlement(rules) -> None:
    assert _tada(_public(rules, vehicle="Flight", fare="5600")[0], rules).status == "FAIL"
    assert _tada(_public(rules, designation="General Manager", vehicle="Flight", fare="5600")[0], rules).status == "PASS"
    assert _tada(_public(rules, vehicle="Cab", fare="210")[0], rules).status == "PASS"


def test_auto_above_500_fails_and_a_cash_voucher_now_covers_200_to_500(rules) -> None:
    """Check point 4: an auto to site, as approved, is settled by a cash voucher
    or UPI up to Rs 500. The policy's own 5iv made UPI mandatory above Rs 200;
    the check point lifts that, so a cash voucher is no longer a finding. The
    Rs 500 ceiling itself stands."""
    from modules.master_rules import normalize_label

    assert _tada(_pick(_public(rules, auto="650"), "Local Auto"), rules).status == "FAIL"
    mid = _pick(_public(rules, auto="350"), "Local Auto")
    assert mid.expense_subgroup == "Local Auto Charges (Rs 200-500)"
    key = (normalize_label("Tour Expense"), normalize_label(mid.expense_subgroup))
    req = rules.supporting_requirements[key]
    assert req.required_document_type == "Cash voucher / UPI"
    assert req.any_one_of and not req.payment_proof_required


def test_unknown_designation_and_city_mismatch_are_suspect(rules) -> None:
    assert _tada(_pick(_public(rules, designation="Site Supervisor", da="300"), "Daily"), rules).status == "SUSPECT"
    line = _pick(_public(rules, city="A", to="Lucknow", da="200"), "Daily")  # Lucknow is category B
    res = _tada(line, rules)
    assert res.status == "SUSPECT" and "category B" in res.uncertainties[0]


def test_other_expenses_need_toll_or_justification(rules) -> None:
    assert _tada(_pick(_public(rules, other="120"), "Other"), rules).status == "SUSPECT"
    assert _tada(_pick(_public(rules, other="120", remarks="Toll and parking"), "Other"), rules).status == "PASS"


def test_cash_lines_report_na(rules) -> None:
    from tests.test_voucher_validator import _sample_line

    assert check_tada(_sample_line(), rules.tada).status == "N/A"


# ------------------------------------------------------- whole-line decisions


def _evidence(*atts) -> VoucherEvidenceBundle:
    return VoucherEvidenceBundle(voucher_id="aaaa-1111", voucher_no="CPV/9001/26-27", attachments=list(atts))


def _att(name, **g):
    data = {"readability": "Clear", "extraction_confidence": 0.95, "uncertainties": [], "merchant_name": "X"}
    data.update(g)
    return AnalyzedAttachment(attachment_no=name, original_filename=name, local_path=name, file_extension="pdf",
                              sha256_hash=f"h-{name}", is_supported=True, is_readable=True,
                              gemini_status="SUCCESS", gemini_model="m", gemini_data=data)


def test_da_only_voucher_without_bills_is_approved(rules) -> None:
    line = _public(rules, da="200")[0]
    assert line.expense_subgroup == "Daily Allowance"
    report = validate_voucher_line(line, _evidence(), rules, historical_claims=[])
    assert decide_voucher_line(report).final_decision == "APPROVE", report


def test_personal_vehicle_without_hod_approval_is_disapproved(rules) -> None:
    line = _lines(_detail_html(), rules)[0]
    report = validate_voucher_line(line, _evidence(), rules, historical_claims=[])
    dec = decide_voucher_line(report)
    assert dec.final_decision == "DISAPPROVE"
    assert "HOD approval" in report.supporting_doc_verification.issues[0]


def test_a_lodging_bill_needs_payment_proof_even_if_sealed_and_small(rules) -> None:
    """Cash vouchers exempt a sealed invoice <= INR 5,000 from payment proof;
    TADA 6b does not. Lodging is where that still bites - the check points
    leave it asking for the hotel invoice and the payment both."""
    line = _pick(_public(rules, lodging="4500", halt=True), "Lodging")
    bill = _att("hotel.pdf", document_type="Hotel invoice", extracted_amount=4500.0, has_seal_or_signature=True,
                document_date="2026-12-04", satisfies_requirements=["Hotel invoice"])
    report = validate_voucher_line(line, _evidence(bill), rules, historical_claims=[])
    assert report.supporting_doc_verification.status == "FAIL"
    assert any("payment proof" in i.lower() for i in report.supporting_doc_verification.issues)


def test_a_bus_ticket_alone_now_settles_the_fare(rules) -> None:
    """Check point 7: a bus or train journey, as approved, is settled by the
    ticket or by UPI. TADA 6b asks for payment proof in all cases and the
    check point names the ticket on its own, so the ticket is enough."""
    line = _public(rules, vehicle="Bus", fare="450")[0]
    bill = _att("ticket.pdf", document_type="Bus ticket invoice", extracted_amount=450.0, has_seal_or_signature=True,
                document_date="2026-12-04", satisfies_requirements=["Ticket"])
    report = validate_voucher_line(line, _evidence(bill), rules, historical_claims=[])
    assert report.supporting_doc_verification.status == "PASS", report.supporting_doc_verification


def test_claim_after_seven_days_fails_check_e(rules) -> None:
    html = _detail_html(vtype="Public Vehicle", designation="Executive", rows=[
        dict(date="20-Nov-2026", city="B", frm="a", to="b", st="08:00 AM", et="09:00 PM", halt=False, vehicle="Bus", da="200")])
    line = _lines(html, rules)[0]  # submitted 05-Dec-2026
    report = validate_voucher_line(line, _evidence(), rules, historical_claims=[])
    assert report.date_verification.status == "FAIL"


# --------------------------------------------------------------- workbook


def test_tada_workbook_edits_take_effect(tmp_path: Path) -> None:
    import openpyxl

    path = create_tada_workbook(tmp_path / "tada.xlsx")
    wb = openpyxl.load_workbook(path)
    ws = wb["Lodging_DA"]
    for row in ws.iter_rows(min_row=2):
        if row[0].value == "executive":
            row[3].value = 1500  # Lodging B
    wb["Settings"].append(["two_wheeler_rate_per_km", 4.0])
    wb.save(path)
    t = load_tada_rules(path)
    assert t.lodging["executive"]["B"] == 1500
    assert t.s("two_wheeler_rate_per_km") == 4.0
    assert t.lodging["gm"]["A"] is None  # "Actual"
    assert t.city_category["lucknow"] == "B"


def test_app_ride_receipt_counts_as_booking_and_payment_proof(rules) -> None:
    # Live case CPV/7418: Uber receipt, paid cash; Gemini ticked both requirements.
    line = _public(rules, vehicle="Cab", fare="210")[0]
    uber = _att("210.pdf", document_type="Receipt", extracted_amount=209.76, payment_method="Cash",
                document_date="2026-12-04", merchant_name="Uber",
                satisfies_requirements=["Travel ticket / booking invoice", "Payment Proof"])
    report = validate_voucher_line(line, _evidence(uber), rules, historical_claims=[])
    assert decide_voucher_line(report).final_decision == "APPROVE", report


def test_restaurant_bill_without_company_gstn_is_fine_on_a_tour(rules) -> None:
    line = _public(rules, da="0", food="180")[0]
    bill = _att("food.jpg", document_type="GST Invoice", extracted_amount=180.0, gstin_supplier="09ABCDE1234F1Z5",
                gst_amount=8.57, document_date="2026-12-04", satisfies_requirements=["Food bill", "Payment Proof"])
    report = validate_voucher_line(line, _evidence(bill), rules, historical_claims=[])
    assert not any("GSTN" in u for u in report.amount_verification.uncertainties)


# ------------------------------------------- multiple supportings per expense


def test_multiple_food_bills_from_different_restaurants_sum_to_claim(rules) -> None:
    # Employee ate at two places (400 + 300 = 700) with 2 bills and 2 UPI proofs.
    # A 2-day tour, so the DGM's full category-B DA of 700+ applies (half would be 425).
    line = _pick(_public_multiday(rules, designation="DGM", da="0", food="700"), "Food")
    b1 = _att("rest1.jpg", document_type="GST Invoice", merchant_name="Alpha Dhaba",
              extracted_amount=400.0, document_date="2026-12-04", satisfies_requirements=["Food bill"])
    u1 = _att("upi1.jpg", document_type="UPI Payment Screenshot", merchant_name="Alpha Dhaba",
              payment_method="UPI", transaction_reference="UTR111111", extracted_amount=400.0,
              document_date="2026-12-04", satisfies_requirements=["Payment Proof"])
    b2 = _att("rest2.jpg", document_type="Non-GST Bill", merchant_name="Beta Cafe",
              extracted_amount=300.0, document_date="2026-12-04", satisfies_requirements=["Food bill"])
    u2 = _att("upi2.jpg", document_type="UPI Payment Screenshot", merchant_name="Beta Cafe",
              payment_method="UPI", transaction_reference="UTR222222", extracted_amount=300.0,
              document_date="2026-12-04", satisfies_requirements=["Payment Proof"])

    report = validate_voucher_line(line, _evidence(b1, u1, b2, u2), rules, historical_claims=[])
    assert report.amount_verification.status == "PASS", report.amount_verification
    assert report.supporting_doc_verification.status == "PASS", report.supporting_doc_verification
    assert decide_voucher_line(report).final_decision == "APPROVE", report


def test_multiple_food_bills_plus_cab_and_da_on_same_voucher(rules) -> None:
    lines = _lines(_detail_html(vtype="Public Vehicle", designation="DGM", rows=[
        dict(date="04-Dec-2026", city="B", frm="Jaipur", to="Delhi", st="09:00 AM", et="09:00 PM",
             halt=True, vehicle="Cab", fare="210", food="700", da="0"),
        dict(date="05-Dec-2026", city="B", frm="Delhi", to="Jaipur", st="09:00 AM", et="09:00 PM",
             halt=False, vehicle="Cab"),
    ]), rules)
    cab_line = next(l for l in lines if l.expense_subgroup == "Public Transport Fare")
    food_line = next(l for l in lines if l.expense_subgroup == "Food Expenses")

    b1 = _att("rest1.jpg", document_type="GST Invoice", merchant_name="Alpha Dhaba",
              extracted_amount=400.0, document_date="2026-12-04", satisfies_requirements=["Food bill"])
    u1 = _att("upi1.jpg", document_type="UPI Payment Screenshot", merchant_name="Alpha Dhaba",
              payment_method="UPI", transaction_reference="UTR111111", extracted_amount=400.0,
              document_date="2026-12-04", satisfies_requirements=["Payment Proof"])
    b2 = _att("rest2.jpg", document_type="Non-GST Bill", merchant_name="Beta Cafe",
              extracted_amount=300.0, document_date="2026-12-04", satisfies_requirements=["Food bill"])
    u2 = _att("upi2.jpg", document_type="UPI Payment Screenshot", merchant_name="Beta Cafe",
              payment_method="UPI", transaction_reference="UTR222222", extracted_amount=300.0,
              document_date="2026-12-04", satisfies_requirements=["Payment Proof"])
    uber = _att("uber.pdf", document_type="Receipt", merchant_name="Uber", payment_method="Cash",
                extracted_amount=209.76, document_date="2026-12-04",
                satisfies_requirements=["Travel ticket / booking invoice", "Payment Proof"])
    ev = _evidence(b1, u1, b2, u2, uber)

    food_dec = decide_voucher_line(validate_voucher_line(food_line, ev, rules, [], voucher_line_count=len(lines)))
    cab_dec = decide_voucher_line(validate_voucher_line(cab_line, ev, rules, [], voucher_line_count=len(lines)))
    assert food_dec.final_decision == "APPROVE", food_dec
    assert cab_dec.final_decision == "APPROVE", cab_dec


def test_single_bill_plus_matching_upi_does_not_double_count_amount(rules) -> None:
    line = _public(rules, designation="DGM", da="0", food="800")[0]
    b1 = _att("rest1.jpg", document_type="GST Invoice", merchant_name="Alpha Dhaba",
              extracted_amount=400.0, document_date="2026-12-04", satisfies_requirements=["Food bill"])
    u1 = _att("upi1.jpg", document_type="UPI Payment Screenshot", merchant_name="Alpha Dhaba",
              payment_method="UPI", transaction_reference="UTR111111", extracted_amount=400.0,
              document_date="2026-12-04", satisfies_requirements=["Payment Proof"])
    report = validate_voucher_line(line, _evidence(b1, u1), rules, historical_claims=[])
    assert report.amount_verification.status == "FAIL"
    assert decide_voucher_line(report).final_decision == "DISAPPROVE"


def test_cab_without_cab_bill_fails_even_when_food_bill_exists(rules) -> None:
    lines = _lines(_detail_html(vtype="Public Vehicle", designation="DGM", rows=[
        dict(date="04-Dec-2026", city="B", frm="Jaipur", to="Jaipur", st="09:00 AM", et="09:00 PM",
             halt=False, vehicle="Cab", fare="400", food="400", da="0")
    ]), rules)
    cab_line = next(l for l in lines if l.expense_subgroup == "Public Transport Fare")
    food_bill = _att("rest1.jpg", document_type="GST Invoice", merchant_name="Alpha Dhaba",
                     extracted_amount=400.0, document_date="2026-12-04", satisfies_requirements=["Food bill"])
    food_upi = _att("upi1.jpg", document_type="UPI Payment Screenshot", merchant_name="Alpha Dhaba",
                    payment_method="UPI", transaction_reference="UTR111111", extracted_amount=400.0,
                    document_date="2026-12-04", satisfies_requirements=["Payment Proof"])
    report = validate_voucher_line(cab_line, _evidence(food_bill, food_upi), rules, [], voucher_line_count=len(lines))
    assert decide_voucher_line(report).final_decision == "DISAPPROVE"


# ------------------------------- city-to-city vehicle master vs cab bill


def test_city_to_city_vehicle_master_allows_less_rejects_more_and_cab_uses_bill(tmp_path: Path) -> None:
    import openpyxl

    create_master_rules_workbook(tmp_path / "rules.xlsx")
    r = load_expense_rules(tmp_path / "rules.xlsx")
    tada_path = create_tada_workbook(tmp_path / "tada.xlsx")
    wb = openpyxl.load_workbook(tada_path)
    ws = wb["Vehicle_Rates"]
    ws.append(["Jaipur", "Ajmer", "Personal Bike", None, None, 450, "YES", "Fixed cap"])
    ws.append(["Jaipur", "Kota", "Bus", 250, 1.5, None, "YES", "Distance x rate = 375"])
    ws.append(["Jaipur", "Udaipur", "Personal Car", 400, None, None, "YES", "Uses 4W setting 10/km = 4000"])
    wb.save(tada_path)
    register_tour_rules(r, load_tada_rules(tada_path))

    # 1. Claiming LESS than master (400 <= 450) -> PASS
    bike_less = _lines(_detail_html(vtype="Personal Vehicle", rows=[
        dict(date="04-Dec-2026", city="B", frm="Jaipur", to="Ajmer", st="09:00 AM", et="05:00 PM",
             halt=False, vehicle="personal bike", km="0", fare="400")
    ]), r)[0]
    assert bike_less.tour["master_allowed_amount"] == 450.0
    assert _tada(bike_less, r).status == "PASS"

    # 2. Reverse direction (Ajmer -> Jaipur, bidirectional=YES) EQUAL to master (450 <= 450) -> PASS
    bike_rev = _lines(_detail_html(vtype="Personal Vehicle", rows=[
        dict(date="04-Dec-2026", city="B", frm="Ajmer", to="Jaipur", st="09:00 AM", et="05:00 PM",
             halt=False, vehicle="personal bike", km="0", fare="450")
    ]), r)[0]
    assert _tada(bike_rev, r).status == "PASS"

    # 3. Claiming MORE than master (500 > 450) -> FAIL (DISAPPROVE)
    bike_over = _lines(_detail_html(vtype="Personal Vehicle", rows=[
        dict(date="04-Dec-2026", city="B", frm="Jaipur", to="Ajmer", st="09:00 AM", et="05:00 PM",
             halt=False, vehicle="personal bike", km="0", fare="500")
    ]), r)[0]
    res_over = _tada(bike_over, r)
    assert res_over.status == "FAIL" and "450.00" in res_over.issues[0]

    # 4. Bus Distance * Rate (250 * 1.5 = 375): 300 passes, 450 fails
    bus_ok = _public(r, frm="Jaipur", to="Kota", vehicle="Bus", fare="300", da="0")[0]
    assert bus_ok.tour["master_allowed_amount"] == 375.0
    assert _tada(bus_ok, r).status == "PASS"
    bus_over = _public(r, frm="Jaipur", to="Kota", vehicle="Bus", fare="450", da="0")[0]
    assert _tada(bus_over, r).status == "FAIL"

    # 5. Personal Car using 4W rate from Settings (400 km * 10 = 4000): 3500 passes, 4200 fails
    car_ok = _lines(_detail_html(vtype="Personal Vehicle", rows=[
        dict(date="04-Dec-2026", city="B", frm="Jaipur", to="Udaipur", st="08:00 AM", et="08:00 PM",
             halt=False, vehicle="personal car - petrol", km="0", fare="3500")
    ]), r)[0]
    assert car_ok.tour["master_allowed_amount"] == 4000.0
    assert _tada(car_ok, r).status == "PASS"

    # 6. Unknown route when Vehicle_Rates is populated -> SUSPECT (never DISAPPROVE)
    unknown_route = _public(r, frm="Jaipur", to="Bikaner", vehicle="Bus", fare="350", da="0")[0]
    assert _tada(unknown_route, r).status == "SUSPECT"

    # 7. Cab bypasses Vehicle_Rates and verifies from uploaded Cab supporting bill
    cab_line = _public(r, frm="Jaipur", to="Ajmer", vehicle="Cab", fare="1200", da="0")[0]
    assert cab_line.tour["master_allowed_amount"] is None
    assert _tada(cab_line, r).status == "PASS"
    cab_bill = _att("cab.pdf", document_type="Receipt", merchant_name="Uber", payment_method="UPI",
                    transaction_reference="UTR999999", extracted_amount=1200.0, document_date="2026-12-04",
                    satisfies_requirements=["Travel ticket / booking invoice", "Payment Proof"])
    assert decide_voucher_line(validate_voucher_line(cab_line, _evidence(cab_bill), r, [])).final_decision == "APPROVE"
    # Mismatched cab bill -> DISAPPROVE
    wrong_cab_bill = _att("cab.pdf", document_type="Receipt", merchant_name="Uber", payment_method="UPI",
                          transaction_reference="UTR999999", extracted_amount=800.0, document_date="2026-12-04",
                          satisfies_requirements=["Travel ticket / booking invoice", "Payment Proof"])
    assert decide_voucher_line(validate_voucher_line(cab_line, _evidence(wrong_cab_bill), r, [])).final_decision == "DISAPPROVE"


# ----------------------------------------- separate cash vs tour Excel reports


def test_cash_and_tour_excel_reports_are_generated_separately(tmp_path: Path, monkeypatch) -> None:
    import openpyxl
    import main
    from config import load_config
    from database.database import VoucherDatabase
    from tests.test_voucher_validator import _sample_line

    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    cfg = load_config()
    create_master_rules_workbook(tmp_path / "rules.xlsx")
    r = load_expense_rules(tmp_path / "rules.xlsx")
    register_tour_rules(r, load_tada_rules(tmp_path / "tada.xlsx"))
    db = VoucherDatabase(cfg.paths.database_path)
    stats = {k: 0 for k in ("new_items", "updated_items", "approve_count", "disapprove_count",
                            "suspect_count", "technical_error_count", "documents_ai_read")}

    cash_line = _sample_line(voucher_id="cash-1", voucher_no="GPV/101")
    cash_line.source_hash = "cash-1"
    tour_line = _lines(_detail_html(vtype="Personal Vehicle", rows=[
        dict(date="04-Dec-2026", city="B", frm="Jaipur", to="Ajmer", st="09:00 AM", et="05:00 PM",
             halt=False, vehicle="personal bike", km="20", fare="67")
    ]), r)[0]

    checker = main.VoucherChecker(cfg, db, r, "r-sep", False, stats, emit=lambda _m: None)
    checker.submit("cash-1", [cash_line], [], "")
    checker.submit("tour-1", [tour_line], [], "")
    checker.finish()

    main._write_reports(cfg, {"cash-1"}, lambda _m: None, voucher_kind="cash")
    main._write_reports(cfg, {tour_line.voucher_id}, lambda _m: None, voucher_kind="tour")

    out = cfg.paths.output_dir
    cash_all = openpyxl.load_workbook(out / main.ALL_REPORT_NAME)
    tour_all = openpyxl.load_workbook(out / main.TOUR_ALL_REPORT_NAME)
    tour_run = openpyxl.load_workbook(out / main.TOUR_RUN_REPORT_NAME)

    assert "Voucher_Verification" in cash_all.sheetnames
    assert "Tour_Expense_Verification" in tour_all.sheetnames
    assert "Tour_Expense_Verification" in tour_run.sheetnames

    cash_vids = [row[0] for row in cash_all["Voucher_Verification"].iter_rows(min_row=2, values_only=True)]
    tour_vids = [row[0] for row in tour_all["Tour_Expense_Verification"].iter_rows(min_row=2, values_only=True)]
    assert cash_vids == ["GPV/101"]
    assert tour_vids == ["CPV/9001/26-27"]


# -------------------------------------- Voucher Category (Manual / DPMS / O&M)


def _categorised(rules, category: str, frm: str = "Jaipur", to: str = "Udaipur"):
    """One public-fare tour line carrying a Voucher Category, as the list grid
    supplies it. The detail page has no such control, so it is set afterwards -
    which is exactly what fetch_tour_voucher_detail does."""
    record = parse_tour_detail_html(
        _detail_html(vtype="Public Vehicle", designation="Executive", rows=[
            dict(date="04-Dec-2026", city="B", frm=frm, to=to, st="09:00 AM", et="07:00 PM",
                 halt=False, vehicle="Bus", fare="500", da="0")
        ]), "aaaa-1111", source_url=URL)
    record.voucher_category = category
    lines = normalize_tour_record(record, rules.tada)
    return next(l for l in lines if l.expense_subgroup == "Public Transport Fare"), lines


def test_list_grid_carries_the_voucher_category() -> None:
    rows = parse_tour_list_html(LIST_HTML, base_url=URL)
    assert rows[0].voucher_category == "Manual"


def test_category_reaches_the_report_context(rules) -> None:
    line, _ = _categorised(rules, "DPMS")
    assert line.tour["voucher_category"] == "DPMS"


@pytest.mark.parametrize("category", ["DPMS", "O&M", "O & M", "o&m"])
def test_system_raised_vouchers_need_no_supporting_document(rules, category) -> None:
    """DPMS and O&M tours are raised from system data and paid on distance, so
    there is no bill to attach. Demanding one reported every such voucher as
    missing a document that was never meant to exist."""
    line, lines = _categorised(rules, category)
    report = validate_voucher_line(line, _evidence(), rules, [], voucher_line_count=len(lines))
    decision = decide_voucher_line(report)
    assert report.supporting_doc_verification.status == "PASS"
    assert decision.final_decision == "APPROVE"
    assert "no supporting document is expected" in decision.decision_reason


def test_a_manual_voucher_outside_jaipur_still_needs_its_ticket(rules) -> None:
    line, lines = _categorised(rules, "Manual", frm="Jaipur", to="Udaipur")
    report = validate_voucher_line(line, _evidence(), rules, [], voucher_line_count=len(lines))
    assert report.supporting_doc_verification.status == "FAIL"
    assert decide_voucher_line(report).final_decision == "DISAPPROVE"


def test_a_manual_voucher_inside_jaipur_does_not(rules) -> None:
    """A local run has no ticket to show."""
    line, lines = _categorised(rules, "Manual", frm="Jaipur HO", to="Jaipur Sitapura")
    report = validate_voucher_line(line, _evidence(), rules, [], voucher_line_count=len(lines))
    assert report.supporting_doc_verification.status == "PASS"
    assert decide_voucher_line(report).final_decision == "APPROVE"


def test_an_unknown_place_is_not_treated_as_local(rules) -> None:
    """Silence is not permission: a blank origin must not waive the ticket."""
    line, lines = _categorised(rules, "Manual", frm="", to="Jaipur")
    report = validate_voucher_line(line, _evidence(), rules, [], voucher_line_count=len(lines))
    assert report.supporting_doc_verification.status == "FAIL"


def test_a_blank_category_keeps_the_old_strict_behaviour(rules) -> None:
    """Vouchers fetched before this column was read must not start passing."""
    line, lines = _categorised(rules, "")
    report = validate_voucher_line(line, _evidence(), rules, [], voucher_line_count=len(lines))
    assert report.supporting_doc_verification.status == "FAIL"


def test_a_waived_voucher_is_still_checked_against_the_per_km_rate(rules) -> None:
    """Only the paperwork is waived. An O&M claim far above the policy distance
    rate must still be caught - that check is the whole point of the category."""
    record = parse_tour_detail_html(
        _detail_html(vtype="Personal Vehicle", designation="Executive", rows=[
            dict(date="04-Dec-2026", city="B", frm="Jaipur", to="Udaipur", st="09:00 AM", et="07:00 PM",
                 halt=False, vehicle="personal bike", km="100", fare="5000", da="0")
        ]), "aaaa-1111", source_url=URL)
    record.voucher_category = "O&M"
    lines = normalize_tour_record(record, rules.tada)
    line = next(l for l in lines if l.expense_subgroup.startswith("Personal Vehicle"))
    assert _tada(line, rules).status == "FAIL"      # 100 km x Rs 3.35 is Rs 335, not Rs 5,000


@pytest.mark.parametrize("frm,to", [
    ("Jaipur", "Jaipur local"),        # how it is actually typed in iERP
    ("Jaipur HO", "Jaipur Sitapura"),  # a locality is still the same city
])
def test_a_public_vehicle_inside_jaipur_needs_no_ticket(rules, frm, to) -> None:
    line, lines = _categorised(rules, "Manual", frm=frm, to=to)
    report = validate_voucher_line(line, _evidence(), rules, [], voucher_line_count=len(lines))
    assert report.supporting_doc_verification.status == "PASS"


@pytest.mark.parametrize("frm,to", [
    ("Deesa", "Deesa"),
    ("Jodhpur Ro", "Jodhpur kailana"),
])
def test_same_city_travel_outside_jaipur_still_needs_a_ticket(rules, frm, to) -> None:
    """The waiver is Jaipur only. A local run elsewhere is still asked for its
    ticket, by decision rather than by oversight."""
    line, lines = _categorised(rules, "Manual", frm=frm, to=to)
    report = validate_voucher_line(line, _evidence(), rules, [], voucher_line_count=len(lines))
    assert report.supporting_doc_verification.status == "FAIL"


@pytest.mark.parametrize("frm,to", [
    ("Weir", "Weir to bayana"),        # a real row: a route typed into one box
    ("Jaipur", "Jaipur to Kotputli"),
    ("Jaipur", "Jaipur se Delhi"),
    ("Jaipur", "Udaipur"),
])
def test_a_route_written_into_one_box_is_not_local(rules, frm, to) -> None:
    """"Weir to Bayana" names two places. Reading it as one city would waive the
    ticket for a journey that plainly left town."""
    line, lines = _categorised(rules, "Manual", frm=frm, to=to)
    report = validate_voucher_line(line, _evidence(), rules, [], voucher_line_count=len(lines))
    assert report.supporting_doc_verification.status == "FAIL"


def test_a_personal_vehicle_inside_jaipur_still_follows_the_normal_rules(rules) -> None:
    """The waiver is for a ticket, so it only applies where there is a ticket.
    A personal-vehicle claim is judged on the per-km rate and its HOD approval,
    not excused because the travel happened to be local."""
    record = parse_tour_detail_html(
        _detail_html(vtype="Personal Vehicle", designation="Executive", rows=[
            dict(date="04-Dec-2026", city="B", frm="Jaipur", to="Jaipur local", st="09:00 AM",
                 et="07:00 PM", halt=False, vehicle="personal bike", km="20", fare="67", da="0")
        ]), "aaaa-1111", source_url=URL)
    record.voucher_category = "Manual"
    lines = normalize_tour_record(record, rules.tada)
    line = next(l for l in lines if l.expense_subgroup.startswith("Personal Vehicle"))
    report = validate_voucher_line(line, _evidence(), rules, [], voucher_line_count=len(lines))
    assert report.supporting_doc_verification.status != "PASS"


# ------------------------------------------------- tour voucher check points
#
# The check points sit on top of the TA/DA policy and mostly widen it: they say
# what a claim can be approved "on the basis of" where the policy named one
# document. Each test below names the check point it stands for, because the
# wording of these is the only record of why a tour line is treated the way it
# is - several of them contradict the policy text they amend.


def _req(rules, subgroup):
    from modules.master_rules import normalize_label
    return rules.supporting_requirements[(normalize_label("Tour Expense"), normalize_label(subgroup))]


def test_cp1_food_on_a_company_vehicle_tour_takes_a_cash_voucher(rules) -> None:
    """1: company vehicle used, food claimed under tour expenses - approved on
    a cash voucher, amount calculated day wise."""
    req = _req(rules, "Food Expenses")
    assert req.any_one_of and "Cash voucher" in req.required_document_type
    assert not req.payment_proof_required, "a cash voucher cannot also carry a payment proof"

    line = _pick(_public(rules, food="300"), "Food")
    voucher = _att("cv.pdf", document_type="Cash Voucher", extracted_amount=300.0,
                   has_self_declaration_details=True, document_date="2026-12-04",
                   satisfies_requirements=["Cash voucher"])
    report = validate_voucher_line(line, _evidence(voucher), rules, historical_claims=[])
    assert report.supporting_doc_verification.status == "PASS", report.supporting_doc_verification


def test_cp2_and_cp12_daily_allowance_needs_no_supporting_document(rules) -> None:
    """12: where the voucher is filled under personal vehicle and the employee
    claims DA, DA is approved with no supporting. 2: several days of food
    claimed inside DA are covered by one cash voucher for those days."""
    req = _req(rules, "Daily Allowance")
    assert not req.mandatory and not req.bill_required and not req.payment_proof_required
    assert not req.any_one_of
    assert "check point 12" in req.additional_instructions.lower()

    line = _pick(_public_multiday(rules, da="400"), "Daily")
    report = validate_voucher_line(line, _evidence(), rules, historical_claims=[])
    assert report.supporting_doc_verification.status == "PASS", report.supporting_doc_verification


def test_cp3_and_cp4_an_auto_or_online_cab_is_capped_at_500(rules) -> None:
    """3: cab or bike booked online, up to Rs 500. 4: auto to site, as
    approved, up to Rs 500."""
    assert rules.tada.s("online_cab_max") == 500.0
    assert rules.tada.s("site_auto_max") == 500.0
    assert _tada(_pick(_public(rules, auto="650"), "Local Auto"), rules).status == "FAIL"
    assert _tada(_pick(_public(rules, auto="500"), "Local Auto"), rules).status == "PASS"


def test_cp5_autos_under_the_ride_limit_can_still_break_the_monthly_one(rules) -> None:
    """5: auto charged monthly is approved up to Rs 1,000 for the month. Three
    Rs 400 rides are each within the per-ride limit and Rs 1,200 for the
    month, which is the case a per-ride check cannot catch."""
    assert rules.tada.s("monthly_auto_max") == 1000.0
    rows = [dict(date=f"0{d}-Dec-2026", city="B", frm="Lucknow", to="Kanpur", st="08:00 AM",
                 et="09:00 PM", halt=(d < 6), vehicle="Bus", auto="400") for d in (4, 5, 6)]
    lines = _lines(_detail_html(vtype="Public Vehicle", designation="Executive", rows=rows), rules)
    autos = [l for l in lines if l.expense_subgroup.startswith("Local Auto")]
    assert len(autos) == 3
    res = _tada(autos[0], rules)
    assert res.status == "FAIL"
    assert any("monthly" in i.lower() for i in res.issues), res.issues


def test_cp6_and_cp9_per_km_rates_are_the_policy_rates(rules) -> None:
    """6: personal bike Rs 3.35 per km. 9: personal car Rs 10 per km."""
    assert rules.tada.s("two_wheeler_rate_per_km") == 3.35
    assert rules.tada.s("four_wheeler_rate_per_km") == 10.0


def test_cp7_a_ticket_or_upi_settles_a_fare_but_something_is_needed(rules) -> None:
    """7: bus or train, as approved, on the ticket or UPI. Either one - but the
    choice is which document, not whether to attach one."""
    req = _req(rules, "Public Transport Fare")
    assert req.required_document_type == "Ticket / UPI" and req.any_one_of

    line = _public(rules, vehicle="Bus", fare="450")[0]
    report = validate_voucher_line(line, _evidence(), rules, historical_claims=[])
    assert report.supporting_doc_verification.status == "FAIL"


def test_cp8_other_expenses_take_a_toll_statement_or_upi(rules) -> None:
    """8: other expenses during a tour, on a toll statement or UPI."""
    req = _req(rules, "Other Expenses")
    assert req.required_document_type == "Toll statement / UPI" and req.any_one_of


def test_cp10_an_invoice_and_upi_of_the_same_amount_are_one_payment(rules) -> None:
    """10: where an invoice and a UPI show the same amount they are the same
    payment and are not summed; where they differ, both are counted."""
    line = _pick(_public(rules, food="400"), "Food")
    bill = _att("b.pdf", document_type="Tax Invoice", merchant_name="Alpha Dhaba", extracted_amount=400.0,
                document_date="2026-12-04", satisfies_requirements=["Food bill"])
    upi = _att("u.jpg", document_type="UPI Payment Screenshot", merchant_name="Alpha Dhaba", payment_method="UPI",
               transaction_reference="UTR1", extracted_amount=400.0, document_date="2026-12-04",
               satisfies_requirements=["Payment Proof"])
    report = validate_voucher_line(line, _evidence(bill, upi), rules, historical_claims=[])
    assert report.amount_verification.status == "PASS", report.amount_verification

    # Different amounts are two payments and add up: a Rs 400 bill and a Rs 150
    # UPI settle a Rs 550 claim. Deduplicating those would leave Rs 400 against
    # Rs 550 and report a mismatch that is not there.
    line2 = _pick(_public(rules, food="550"), "Food")
    other = _att("u2.jpg", document_type="UPI Payment Screenshot", merchant_name="Beta Cafe", payment_method="UPI",
                 transaction_reference="UTR2", extracted_amount=150.0, document_date="2026-12-04",
                 satisfies_requirements=["Payment Proof"])
    report2 = validate_voucher_line(line2, _evidence(bill, other), rules, historical_claims=[])
    assert report2.amount_verification.status == "PASS", report2.amount_verification


def test_cp11_a_company_vehicle_runs_on_a_petrol_slip_or_upi(rules) -> None:
    """11: travelling on a company vehicle is approved on a petrol slip or UPI."""
    req = _req(rules, "Company / Rental Vehicle")
    assert req.required_document_type == "Petrol slip / UPI" and req.any_one_of
