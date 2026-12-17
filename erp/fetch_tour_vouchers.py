"""Retrieve Tour Expense vouchers (WklyTourDetailTabulars.aspx) from Desire iERP.

Confirmed against the live iERP on 05-Dec-2026 and the "Tour Voucher" walkthrough:

    Default.aspx -> sidebar ACCOUNT ENTRY -> Tour Expense -> Edit
        -> /DesireIERP/General/WklyTourDetailTabulars.aspx           (filter + list)
           -> WklyTourDetailTabular.aspx?WklyTourDetailId=<GUID>      (one voucher)
              -> ViewUploadedFiles.aspx?recordId=<GUID>&parent=WklyTourDetailTabular.aspx

Like CashPayVouchers.aspx, the list page is reached by walking the menu (the
submenu link is matched by href), and the supportings popup is the same
ViewUploadedFiles page, so erp.fetch_attachments works unchanged.

Two traps specific to this page:
  * The EmpId filter defaults to the SIGNED-IN user. Left alone, the grid shows
    only that person's tours. It must be set to <ALL>.
  * The date filters are "Tour From Date" / "Tour (Till) Date" (txtFromDate /
    txtToDate), not "Date (From)/(Till)" as on the cash page.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup

from config import AppConfig
from erp.erp_client import (
    ERPNavigationError,
    click_and_navigate,
    describe_page,
    click_postback,
    wait_for_url_contains,
    wait_visible,
    capture_dom_inventory,
    find_first_visible_locator,
    read_stable_content,
    retry_on_network_error,
)
from erp.fetch_vouchers import (
    VoucherRecord,
    VoucherSummary,
    VoucherWorkflowEntry,
    _VIEW_UPLOAD_RE,
    _clean_text,
    _find_table_by_headers,
    _parse_amount,
    _selected_option_text,
    select_employee,
)

logger = logging.getLogger(__name__)

LIST_PAGE = "WklyTourDetailTabulars.aspx"
DETAIL_PAGE = "WklyTourDetailTabular.aspx"


@dataclass
class TourLine:
    """One row of the Tour Expense Details grid (gdvTourExpenLns)."""

    line_no: int
    visit_date: str = ""
    city_type: str = ""
    from_place: str = ""
    to_place: str = ""
    start_time: str = ""
    end_time: str = ""
    night_halt: bool = False
    traveling_by: str = ""          # personal: "personal bike"/"personal car - petrol"; public: free text
    total_reading_km: float = 0.0   # personal vehicle only
    fare_amount: float = 0.0        # public fare, or fuel amount for a personal vehicle
    auto_charges: float = 0.0
    lodging: float = 0.0
    daily_allowance: float = 0.0
    food_expenses: float = 0.0
    other_expenses: float = 0.0

    @property
    def total(self) -> float:
        return round(self.fare_amount + self.auto_charges + self.lodging + self.daily_allowance
                     + self.food_expenses + self.other_expenses, 2)


@dataclass
class TourVoucherRecord(VoucherRecord):
    """A tour voucher. Inherits the fields the attachment downloader and
    normaliser already use (voucher_id, voucher_no, source_url, employee, project,
    view_upload_files_url, workflow_history)."""

    tour_voucher_type: str = ""     # Personal Vehicle / Public Vehicle / Company Vehicle
    voucher_category: str = ""      # Manual / DPMS / O&M - from the list row, not the detail page
    designation: str = ""
    grade: str = ""
    from_date: str = ""
    to_date: str = ""
    total_days: float = 0.0
    with_whom: str = ""
    expense_remarks: str = ""
    supporting_doc_remark: str = ""
    self_declaration: bool = False
    created_on: str = ""
    status: str = ""
    tour_lines: list[TourLine] = field(default_factory=list)


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------

def extract_tour_id_from_href(href: str) -> str:
    for key, values in parse_qs(urlparse(href).query).items():
        if key.lower() == "wklytourdetailid" and values:
            return values[0].strip()
    return ""


def parse_tour_list_html(html: str, base_url: str) -> list[VoucherSummary]:
    """Rows of the Tour Detail (list) grid, gdvEmps.

    Columns: [chk, Tour Print, Voucher Print, Emp Name (link), No, Submission Date,
    From Date, Dept Name, Designation, Created On, Status, Status Date,
    Voucher Type, Tour Amount, DA Amount, Total Amount, Voucher Category, ...]
    The detail link sits on the employee name, so columns are found by header
    text, not position.
    """
    soup = BeautifulSoup(html, "lxml")
    table = soup.find("table", id=lambda x: x and x.endswith("gdvEmps"))
    if table is None:
        table, _ = _find_table_by_headers(soup, {"emp name", "voucher type"})
    if table is None:
        return []
    header_cells = table.find("tr").find_all(["th", "td"])
    headers = [_clean_text(h.get_text()).lower() for h in header_cells]

    def col(name: str) -> int:
        return next((i for i, h in enumerate(headers) if h == name), -1)

    idx = {k: col(k) for k in ("emp name", "no", "submission date", "from date", "dept name", "designation",
                               "created on", "status", "status date", "voucher type", "total amount",
                               "voucher category")}
    out: list[VoucherSummary] = []
    seen: set[str] = set()
    for tr in table.find_all("tr")[1:]:
        link = tr.find("a", href=re.compile(DETAIL_PAGE, re.I))
        if link is None:
            continue
        voucher_id = extract_tour_id_from_href(link["href"])
        if not voucher_id or voucher_id in seen:
            continue
        seen.add(voucher_id)
        cells = [_clean_text(td.get_text(" ")) for td in tr.find_all("td", recursive=False)]

        def cell(name: str) -> str:
            i = idx.get(name, -1)
            return cells[i] if 0 <= i < len(cells) else ""

        out.append(
            VoucherSummary(
                voucher_id=voucher_id,
                voucher_no=cell("no").replace(" ", ""),
                voucher_url=urljoin(base_url, link["href"]),
                voucher_date=cell("submission date") or cell("from date"),
                employee_name=cell("emp name") or _clean_text(link.get_text()),
                dept_name=cell("dept name"),
                expense_group=cell("voucher type"),     # Personal / Public / Company Vehicle
                amount=cell("total amount"),
                inserted_on=cell("created on"),
                status=cell("status"),
                status_date=cell("status date"),
                voucher_category=cell("voucher category"),
            )
        )
    return out


def _control(soup: BeautifulSoup, suffix: str) -> Any:
    return soup.find(id=lambda x: x and x.endswith(suffix))


def _value(soup_or_tag: Any, suffix: str) -> str:
    el = soup_or_tag.find(id=lambda x: x and x.endswith(suffix))
    if el is None:
        return ""
    if el.name == "select":
        return _selected_option_text(el)
    if el.name == "textarea":
        return _clean_text(el.get_text())
    if el.name in ("span", "a"):
        return _clean_text(el.get_text())
    if el.get("type") == "checkbox":
        return "1" if el.has_attr("checked") else ""
    return _clean_text(el.get("value"))


def _num(text: str) -> float:
    return _parse_amount(text)


def parse_tour_detail_html(html: str, voucher_id: str, source_url: str = "") -> TourVoucherRecord:
    """Parse WklyTourDetailTabular.aspx (header controls + gdvTourExpenLns + gdvVoucherDetails)."""
    soup = BeautifulSoup(html, "lxml")
    v = lambda suffix: _value(soup, suffix)  # noqa: E731

    record = TourVoucherRecord(
        voucher_id=voucher_id,
        voucher_no=v("txtVoucherNo"),
        source_url=source_url,
        voucher_type="Tour",
        expense_group="Tour Expense",
        submission_date=v("txtdt"),
        project_name=v("ddlDeptId"),
        voucher_date=v("txtdt") or v("ddlFromDt"),
        employee_raw=v("txtName"),
        employee_id=v("hfEmpId"),
        employee_name=v("txtName"),
        total_amount=_num(v("lblDisplayTotalExpense")),
        tour_voucher_type=v("ddlVoucherTypes"),
        designation=v("txtDesignation"),
        grade=v("txtGrade"),
        from_date=v("ddlFromDt"),
        to_date=v("ddlToDt"),
        total_days=_num(v("txtTotalDays")),
        with_whom=v("txtWithWhom"),
        expense_remarks=v("txtExpenseRemarks"),
        supporting_doc_remark=v("txtRemarksSelfDec"),
        self_declaration=bool(v("rbSelf")),
    )

    match = _VIEW_UPLOAD_RE.search(html)
    if match:
        from html import unescape

        record.view_upload_files_url = urljoin(source_url or "", unescape(match.group(0)))
    else:
        record.view_upload_files_url = source_url

    grid = _control(soup, "gdvTourExpenLns")
    if grid is not None:
        for n, tr in enumerate(grid.find_all("tr")[1:], start=1):
            if tr.find(id=lambda x: x and x.endswith("txtVisitDate")) is None:
                continue  # pager / footer rows
            g = lambda suffix: _value(tr, suffix)  # noqa: E731
            traveling = g("ddlCmnyVehicle") or g("txtTravellingBy")
            if traveling.lower() in ("<select>", "select"):
                traveling = ""
            city = g("ddlCityType")
            record.tour_lines.append(
                TourLine(
                    line_no=n,
                    visit_date=g("txtVisitDate"),
                    city_type=city if city in ("A", "B", "C") else "",
                    from_place=g("txtFromPlace"),
                    to_place=g("txtToPlace"),
                    start_time=g("txtExpenseStartTime"),
                    end_time=g("txtExpenseEndTime"),
                    night_halt=bool(g("rdoYes")),
                    traveling_by=traveling,
                    total_reading_km=_num(g("txtTotalReading")),
                    fare_amount=_num(g("txtFareAmount")),
                    auto_charges=_num(g("txtAutoCharges")),
                    lodging=_num(g("txtLodging")),
                    daily_allowance=_num(g("txtDailyAllowance")),
                    food_expenses=_num(g("txtFoodExpenses")),
                    other_expenses=_num(g("txtOtherExpenses")),
                )
            )
    if not record.total_amount:
        record.total_amount = round(sum(li.total for li in record.tour_lines), 2)

    wf = _control(soup, "gdvVoucherDetails")
    if wf is not None:
        for tr in wf.find_all("tr")[1:]:
            c = [_clean_text(td.get_text(" ")) for td in tr.find_all("td", recursive=False)]
            if len(c) >= 8:
                record.workflow_history.append(
                    VoucherWorkflowEntry(
                        ln_no=c[0], voucher_type=c[1], action=c[2], approved_disapproved=c[3],
                        approved_disapproved_on=c[4], approved_disapproved_by=c[5], remarks=c[6],
                        inserted_on=c[7], updated_on=c[8] if len(c) > 8 else "",
                    )
                )
    return record


# --------------------------------------------------------------------------
# Browser steps
# --------------------------------------------------------------------------

_TOUR_EDIT_SELECTOR = f"a[href*='{LIST_PAGE}']"


def navigate_to_tour_vouchers(page: Any, cfg: AppConfig, inspect_dom: bool = False) -> None:
    """Default.aspx -> ACCOUNT ENTRY -> Tour Expense -> Edit (href WklyTourDetailTabulars.aspx)."""
    if "Default.aspx" not in page.url:
        page.goto(cfg.erp.finance_default_url, wait_until="networkidle")
    if "Login.aspx" in page.url:
        raise ERPNavigationError("Session redirected to Login.aspx before opening the Finance module.")

    logger.info("Navigating sidebar: ACCOUNT ENTRY > Tour Expense > Edit")
    account_entry = find_first_visible_locator(
        page, ["a:has-text('ACCOUNT ENTRY')", "span:has-text('ACCOUNT ENTRY')", "text=ACCOUNT ENTRY"], 8000
    )
    if account_entry is None:
        dump = capture_dom_inventory(page, "sidebar_missing", cfg.paths.logs_dir)
        raise ERPNavigationError(f"Could not find the ACCOUNT ENTRY menu on {page.url}. Inspect {dump}.")
    click_postback(account_entry, "the ACCOUNT ENTRY menu", timeout_ms=cfg.erp.navigation_timeout_ms)
    wait_visible(page, "a:text-is('Tour Expense'), a:has-text('Tour Expense')", 10000)

    tour_menu = find_first_visible_locator(page, ["a:text-is('Tour Expense')", "a:has-text('Tour Expense')"], 8000)
    if tour_menu is None:
        dump = capture_dom_inventory(page, "tour_expense_menu_missing", cfg.paths.logs_dir)
        raise ERPNavigationError(f"Could not find 'Tour Expense' under ACCOUNT ENTRY. Inspect {dump}.")
    click_postback(tour_menu, "the Tour Expense menu", timeout_ms=cfg.erp.navigation_timeout_ms)
    # Collapsed submenu links are in the DOM but not clickable: wait for sight of it.
    if not wait_visible(page, _TOUR_EDIT_SELECTOR, 10000):
        logger.warning("Tour Expense submenu did not open; expanding it again.")
        click_postback(tour_menu, "the Tour Expense menu", timeout_ms=cfg.erp.navigation_timeout_ms)
        wait_visible(page, _TOUR_EDIT_SELECTOR, 10000)

    edit_link = page.locator(_TOUR_EDIT_SELECTOR).first
    try:
        click_and_navigate(page, edit_link, "Tour Expense > Edit", cfg.erp.navigation_timeout_ms)
    except Exception as exc:
        dump = capture_dom_inventory(page, "tour_expense_edit_missing", cfg.paths.logs_dir)
        raise ERPNavigationError(f"Could not click Tour Expense > Edit ({exc}). Inspect {dump}.") from exc
    if not wait_for_url_contains(page, LIST_PAGE, cfg.erp.navigation_timeout_ms):
        dump = capture_dom_inventory(page, "tour_list_not_reached", cfg.paths.logs_dir)
        raise ERPNavigationError(
            f"Expected {LIST_PAGE} but landed on {describe_page(page)}. "
            f"iERP may be slow or unreachable from this machine. Inspect {dump}."
        )
    if inspect_dom:
        capture_dom_inventory(page, "tour_vouchers", cfg.paths.logs_dir)


def _set_date(page: Any, suffix: str, value: str) -> bool:
    loc = page.locator(f"input[id$='{suffix}']").first
    try:
        if loc.count():
            loc.evaluate(
                "(el, v) => { el.removeAttribute('readonly'); el.value = v;"
                " el.dispatchEvent(new Event('change', {bubbles: true})); }",
                value,
            )
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def filter_tour_vouchers(
    page: Any,
    cfg: AppConfig,
    from_date: str | None = None,
    till_date: str | None = None,
    inspect_dom: bool = False,
    employee: str | None = None,
) -> list[VoucherSummary]:
    """Open the tour list, filter by tour dates (all employees, or one), parse the grid."""
    navigate_to_tour_vouchers(page, cfg, inspect_dom=inspect_dom)

    export_cb = page.locator("input[id$='chkExportToExcel']").first
    try:
        if export_cb.count() and export_cb.is_checked():
            export_cb.uncheck()
    except Exception:  # noqa: BLE001
        pass

    # EmpId defaults to the SIGNED-IN user: always set it, to <ALL> or the chosen employee.
    select_employee(page, cfg, employee)

    if from_date and not _set_date(page, "txtFromDate", from_date):
        logger.warning("Could not set Tour From Date.")
    if till_date and not _set_date(page, "txtToDate", till_date):
        logger.warning("Could not set Tour (Till) Date.")

    btn = find_first_visible_locator(page, ["input[id$='btnFilter']", "input[type='submit'][value='Filter']"], 3000)
    if btn is None:
        dump = capture_dom_inventory(page, "tour_filter_button_missing", cfg.paths.logs_dir)
        raise ERPNavigationError(f"Could not find Filter on {LIST_PAGE}. Inspect {dump}.")
    click_and_navigate(page, btn, "the Filter button", cfg.erp.navigation_timeout_ms)
    if inspect_dom:
        capture_dom_inventory(page, "tour_vouchers_filtered", cfg.paths.logs_dir)
    summaries = parse_tour_list_html(read_stable_content(page), base_url=page.url)
    logger.info("Found %d tour voucher(s) in %s grid", len(summaries), LIST_PAGE)
    return summaries


def fetch_tour_voucher_detail(page: Any, cfg: AppConfig, summary: VoucherSummary,
                              inspect_dom: bool = False) -> TourVoucherRecord:
    url = summary.voucher_url or urljoin(cfg.erp.cash_pay_voucher_detail_url, f"{DETAIL_PAGE}?WklyTourDetailId={summary.voucher_id}")
    page.goto(url, wait_until="networkidle")
    if "Login.aspx" in page.url:
        raise ERPNavigationError(f"Session expired while opening {DETAIL_PAGE}.")
    if inspect_dom:
        capture_dom_inventory(page, f"tour_{summary.voucher_id}", cfg.paths.logs_dir)
    record = parse_tour_detail_html(read_stable_content(page), summary.voucher_id, source_url=page.url)
    record.voucher_no = record.voucher_no or summary.voucher_no
    record.created_on = summary.inserted_on
    record.status = summary.status
    # The detail page has no Voucher Category control, so it can only come from
    # the list row this voucher was found on.
    record.voucher_category = summary.voucher_category
    if not record.voucher_date:
        record.voucher_date = summary.inserted_on or summary.voucher_date
    logger.info("Parsed tour voucher %s: %d line(s)", record.voucher_no, len(record.tour_lines))
    return record


def fetch_tour_detail_isolated(page: Any, cfg: AppConfig, summary: VoucherSummary,
                               inspect_dom: bool = False) -> tuple[TourVoucherRecord, str]:
    """Never raises: on failure returns the list-row data plus the error."""
    try:
        return retry_on_network_error(
            f"Tour voucher {summary.voucher_no or summary.voucher_id}",
            lambda: fetch_tour_voucher_detail(page, cfg, summary, inspect_dom=inspect_dom),
        ), ""
    except Exception as exc:  # noqa: BLE001
        logger.exception("Failed retrieving tour voucher %s: %s", summary.voucher_no, exc)
        return (
            TourVoucherRecord(
                voucher_id=summary.voucher_id,
                voucher_no=summary.voucher_no,
                source_url=summary.voucher_url,
                voucher_type="Tour",
                expense_group="Tour Expense",
                voucher_date=summary.inserted_on or summary.voucher_date,
                employee_name=summary.employee_name,
                project_name=summary.dept_name,
                total_amount=_parse_amount(summary.amount),
                tour_voucher_type=summary.expense_group,
                voucher_category=summary.voucher_category,
                created_on=summary.inserted_on,
                status=summary.status,
            ),
            str(exc),
        )
