"""Retrieve Cash Payment voucher lists and single-voucher line-item details."""

from __future__ import annotations

import logging
import re
import time
from dataclasses import asdict, dataclass, field
from html import unescape as html_unescape
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup

from config import AppConfig
from erp.erp_client import (
    retry_on_network_error,
    click_and_navigate,
    describe_page,
    click_postback,
    wait_for_url_contains,
    wait_visible,
    ERPNavigationError,
    capture_dom_inventory,
    find_first_visible_locator,
    read_stable_content,
)

logger = logging.getLogger(__name__)

# Captures the WHOLE ViewUploadedFiles.aspx query string, not just recordId: iERP
# appends a further parameter that the page will not open without.
_VIEW_UPLOAD_RE = re.compile(
    r"ViewUploadedFiles\.aspx\?recordId=[0-9a-fA-F-]+[^\s'\"<>\\\\)]*", re.IGNORECASE
)


@dataclass
class VoucherSummary:
    """Row from CashPayVouchers.aspx search grid."""

    voucher_id: str
    voucher_no: str
    voucher_url: str
    voucher_date: str = ""
    employee_name: str = ""
    dept_name: str = ""
    expense_group: str = ""
    amount: str = ""
    inserted_on: str = ""
    status: str = ""
    status_date: str = ""
    # Tour grid only: Manual / DPMS / O&M. It decides whether the claim needs
    # supporting documents at all, and it exists only on the list row - the
    # detail page has no control for it.
    voucher_category: str = ""


@dataclass
class VoucherLineItem:
    """Single expense line item from CashPayVoucher.aspx Cash Payment Lines."""

    line_no: int
    voucher_id: str
    voucher_no: str
    line_date: str = ""
    expense_group: str = ""
    expense_subgroup: str = ""
    amt_before_gst: float = 0.0
    sgst_amount: float = 0.0
    cgst_amount: float = 0.0
    igst_amount: float = 0.0
    amount: float = 0.0
    remarks: str = ""
    supporting_doc_submitted: str = ""


@dataclass
class VoucherWorkflowEntry:
    """Workflow audit history entry from CashPayVoucher.aspx Voucher Details."""

    ln_no: str
    voucher_type: str = ""
    action: str = ""
    approved_disapproved: str = ""
    approved_disapproved_on: str = ""
    approved_disapproved_by: str = ""
    remarks: str = ""
    inserted_on: str = ""
    updated_on: str = ""


@dataclass
class VoucherRecord:
    """Complete single-voucher payload retrieved from CashPayVoucher.aspx."""

    voucher_id: str
    voucher_no: str
    source_url: str
    voucher_type: str = ""
    expense_group: str = ""
    submission_date: str = ""
    project_name: str = ""
    voucher_date: str = ""
    employee_raw: str = ""
    employee_id: str = ""
    employee_name: str = ""
    total_amount: float = 0.0
    view_upload_files_url: str = ""
    line_items: list[VoucherLineItem] = field(default_factory=list)
    disapproved_details: dict[str, str] = field(default_factory=dict)
    workflow_history: list[VoucherWorkflowEntry] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize voucher record to plain dictionaries."""
        return asdict(self)


def _clean_text(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", value).strip()


def _parse_amount(value: str | None) -> float:
    cleaned = _clean_text(value).replace(",", "").replace("₹", "").strip()
    if not cleaned:
        return 0.0
    try:
        return float(Decimal(cleaned))
    except InvalidOperation:
        return 0.0


def _split_employee_field(raw_value: str) -> tuple[str, str]:
    cleaned = _clean_text(raw_value)
    if "-" in cleaned:
        left, right = cleaned.split("-", 1)
        if left.strip().isdigit():
            return left.strip(), right.strip()
    return "", cleaned


# iERP spells the voucher detail parameter CashPayVoucherId. Older code assumed
# "voucherId", which silently matched nothing. Both are accepted here so a link
# in either form still resolves.
_VOUCHER_ID_PARAM_NAMES = {"cashpayvoucherid", "voucherid"}


def extract_voucher_id_from_href(href: str) -> str:
    """Extract the GUID from a CashPayVoucher.aspx?CashPayVoucherId=... link."""
    parsed = urlparse(href)
    params = parse_qs(parsed.query)
    for key, values in params.items():
        if key.lower() in _VOUCHER_ID_PARAM_NAMES and values:
            return values[0].strip()
    return ""


def parse_voucher_list_html(html: str, base_url: str) -> list[VoucherSummary]:
    """Parse CashPayVouchers.aspx results table for voucher links and metadata."""
    soup = BeautifulSoup(html, "lxml")
    summaries: list[VoucherSummary] = []
    seen_ids: set[str] = set()

    for link in soup.find_all("a", href=True):
        href = link["href"]
        href_lower = href.lower()
        if "cashpayvoucher.aspx" not in href_lower or "voucherid=" not in href_lower:
            continue

        voucher_id = extract_voucher_id_from_href(href)
        if not voucher_id or voucher_id in seen_ids:
            continue
        seen_ids.add(voucher_id)

        voucher_no = _clean_text(link.get_text())
        voucher_url = urljoin(base_url, href)

        row = link.find_parent("tr")
        cells = [_clean_text(td.get_text()) for td in row.find_all("td")] if row else []

        # Observed CashPayVouchers.aspx row layout:
        # [expand/checkbox, Print Report, Voucher No, Date, Name, Dept. Name,
        #  Expense Group, Amount, InsertedOn, Status, Status Date, View History]
        voucher_idx = next(
            (i for i, text in enumerate(cells) if voucher_no and voucher_no in text),
            -1,
        )

        def cell_at(offset: int) -> str:
            idx = voucher_idx + offset
            if voucher_idx >= 0 and 0 <= idx < len(cells):
                return cells[idx]
            return ""

        summaries.append(
            VoucherSummary(
                voucher_id=voucher_id,
                voucher_no=voucher_no,
                voucher_url=voucher_url,
                voucher_date=cell_at(1),
                employee_name=cell_at(2),
                dept_name=cell_at(3),
                expense_group=cell_at(4),
                amount=cell_at(5),
                inserted_on=cell_at(6),
                status=cell_at(7),
                status_date=cell_at(8),
            )
        )

    return summaries


# CashPayVoucher.aspx holds its header values in ASP.NET form controls, not in
# label/value table cells, so BeautifulSoup's get_text() returns "" for all of
# them. Reading the controls by their server-side ID suffix is both correct and
# far steadier than matching visible label text, which changes with the UI.
#
# Confirmed against a live DOM inventory of CashPayVoucher.aspx.
_CONTROL_ID_FIELDS: dict[str, tuple[str, ...]] = {
    "voucher no": ("txtVoucherNo",),
    "name": ("txtName",),              # e.g. "492 - SunilKumar Bhardwaj"
    "employee id": ("hfEmpId",),       # hidden field carrying just the code
    "project": ("ddlDeptId",),         # the ERP labels projects "Dept. Name"
    "expense group": ("ddlExpenseGrp",),
    "voucher type": ("ddlVoucherType",),
    "date": ("txtDt",),
    "submission date": ("txtSubmissionDate",),
    "debit/credit (amount)": ("txtDebitCredit",),
    "total expense": ("txtTotalValue",),
}


def _selected_option_text(select_tag: Any) -> str:
    """Return the chosen option of a <select>, never the whole option list."""
    chosen = select_tag.find("option", selected=True)
    if chosen is None:
        # ASP.NET omits the attribute when the first entry is current; that is
        # usually the "<Select>" placeholder, which means nothing is chosen.
        return ""
    text = _clean_text(chosen.get_text())
    if text.lower().strip("<> ") in {"select", "all", ""}:
        return ""
    return text


def _extract_control_values(soup: BeautifulSoup) -> dict[str, str]:
    """Read header values straight from the page's ASP.NET controls by ID suffix."""
    values: dict[str, str] = {}
    for field, suffixes in _CONTROL_ID_FIELDS.items():
        for suffix in suffixes:
            tag = soup.find(id=re.compile(rf"{re.escape(suffix)}$", re.IGNORECASE))
            if tag is None:
                continue
            if tag.name == "select":
                val = _selected_option_text(tag)
            else:
                val = _clean_text(tag.get("value", ""))
            if val:
                values[field] = val
                break
    return values


def _extract_label_value_pairs(soup: BeautifulSoup) -> dict[str, str]:
    """Extract header label -> input/select/span values from CashPayVoucher.aspx."""
    pairs: dict[str, str] = {}
    for cell in soup.find_all(["td", "th", "label", "span"]):
        label_text = _clean_text(cell.get_text()).rstrip(":")
        if not label_text or len(label_text) > 50:
            continue

        if cell.name == "label" and cell.get("for"):
            target = soup.find(id=cell["for"])
            if target is not None:
                val = _read_control_value(target)
                if val:
                    pairs[label_text.lower()] = val
                    continue

        if cell.name in {"td", "th"}:
            sibling = cell.find_next_sibling(["td", "th"])
            if sibling is not None:
                val = _read_control_value(sibling)
                if val:
                    pairs.setdefault(label_text.lower(), val)
    return pairs


def _read_control_value(container: Any) -> str:
    """Read value from an input, select, textarea, or plain text container."""
    select_el = container.find("select") if container.name != "select" else container
    if select_el is not None:
        selected = select_el.find("option", selected=True)
        if selected is not None:
            return _clean_text(selected.get_text())
        first_opt = select_el.find("option")
        return _clean_text(first_opt.get_text()) if first_opt else ""

    input_el = container.find("input") if container.name != "input" else container
    if input_el is not None and input_el.get("type", "").lower() not in {"hidden", "submit", "button"}:
        return _clean_text(input_el.get("value", ""))

    textarea_el = container.find("textarea") if container.name != "textarea" else container
    if textarea_el is not None:
        return _clean_text(textarea_el.get_text())

    return _clean_text(container.get_text())


def _find_table_by_headers(soup: BeautifulSoup, required_headers: set[str]) -> tuple[Any, list[str]] | tuple[None, list[str]]:
    """Find a table whose header row contains all required_headers (case-insensitive)."""
    for table in soup.find_all("table"):
        header_row = table.find("tr")
        if header_row is None:
            continue
        headers = [_clean_text(cell.get_text()).lower() for cell in header_row.find_all(["th", "td"])]
        if required_headers.issubset(set(headers)):
            return table, headers
    return None, []


def parse_voucher_detail_html(
    html: str,
    voucher_id: str,
    source_url: str = "",
    default_view_upload_base: str = "https://ierp.desireenergy.in/DesireIERP/General/ViewUploadedFiles.aspx",
) -> VoucherRecord:
    """Parse CashPayVoucher.aspx HTML into a structured VoucherRecord."""
    soup = BeautifulSoup(html, "lxml")
    # Control IDs are authoritative; visible-label matching is the fallback for
    # any field whose control is missing or renamed.
    pairs = _extract_label_value_pairs(soup)
    pairs.update(_extract_control_values(soup))

    voucher_no = pairs.get("voucher no", "")
    employee_raw = pairs.get("name", "")
    emp_id, emp_name = _split_employee_field(employee_raw)
    # hfEmpId carries the bare employee code when the display field is
    # formatted differently from '<code> - <name>'.
    if not emp_id:
        emp_id = pairs.get('employee id', '')

    total_amount_raw = (
        pairs.get("debit/credit (amount)")
        or pairs.get("total expense")
        or pairs.get("amount")
        or ""
    )

    # Prefer a ViewUploadedFiles.aspx URL actually present in the page, since iERP
    # appends a second parameter beyond recordId that we must not invent. When the
    # page carries no such URL, fall back to the voucher detail page: that link
    # always resolves, and the paperclip icon on it is one click from the files.
    view_upload_url = ""
    match = _VIEW_UPLOAD_RE.search(html)
    if match:
        # The href is HTML-escaped in source (&amp;). Writing that straight
        # into the report produces a link iERP rejects.
        view_upload_url = urljoin(source_url, html_unescape(match.group(0)))
    elif source_url:
        view_upload_url = source_url
    elif voucher_id:
        view_upload_url = f"{default_view_upload_base}?recordId={voucher_id}"

    record = VoucherRecord(
        voucher_id=voucher_id,
        voucher_no=voucher_no,
        source_url=source_url,
        voucher_type=pairs.get("voucher type", ""),
        expense_group=pairs.get("expense group", ""),
        submission_date=pairs.get("submission date", ""),
        project_name=pairs.get("project", ""),
        voucher_date=pairs.get("date", ""),
        employee_raw=employee_raw,
        employee_id=emp_id,
        employee_name=emp_name,
        total_amount=_parse_amount(total_amount_raw),
        view_upload_files_url=view_upload_url,
    )

    # Parse Cash Payment Lines table
    lines_table, line_headers = _find_table_by_headers(
        soup, {"no.", "expense groupname", "expense subgroupname", "amount"}
    )
    if lines_table is not None:
        idx_map = {name: idx for idx, name in enumerate(line_headers)}
        for row in lines_table.find_all("tr")[1:]:
            cells = [_clean_text(td.get_text()) for td in row.find_all("td")]
            if not cells or len(cells) < len(line_headers) - 1:
                continue
            no_text = cells[idx_map["no."]] if "no." in idx_map and idx_map["no."] < len(cells) else ""
            if not no_text.isdigit():
                continue

            def val(col: str) -> str:
                i = idx_map.get(col, -1)
                return cells[i] if 0 <= i < len(cells) else ""

            record.line_items.append(
                VoucherLineItem(
                    line_no=int(no_text),
                    voucher_id=voucher_id,
                    voucher_no=voucher_no,
                    line_date=val("date"),
                    expense_group=val("expense groupname"),
                    expense_subgroup=val("expense subgroupname"),
                    amt_before_gst=_parse_amount(val("amt before gst")),
                    sgst_amount=_parse_amount(val("sgst amount")),
                    cgst_amount=_parse_amount(val("cgst amount")),
                    igst_amount=_parse_amount(val("igst amount")),
                    amount=_parse_amount(val("amount")),
                    remarks=val("remarks"),
                    supporting_doc_submitted=val("supporting doc submitted"),
                )
            )

    # Parse Voucher Details workflow audit table
    wf_table, wf_headers = _find_table_by_headers(
        soup, {"ln. no.", "voucher type", "action", "approved/disapproved"}
    )
    if wf_table is not None:
        wf_map = {name: idx for idx, name in enumerate(wf_headers)}
        for row in wf_table.find_all("tr")[1:]:
            cells = [_clean_text(td.get_text()) for td in row.find_all("td")]
            if len(cells) < 4:
                continue

            def wf_val(col: str) -> str:
                i = wf_map.get(col, -1)
                return cells[i] if 0 <= i < len(cells) else ""

            ln_no = wf_val("ln. no.")
            if not ln_no:
                continue
            record.workflow_history.append(
                VoucherWorkflowEntry(
                    ln_no=ln_no,
                    voucher_type=wf_val("voucher type"),
                    action=wf_val("action"),
                    approved_disapproved=wf_val("approved/disapproved"),
                    approved_disapproved_on=wf_val("approved/disapprovedon"),
                    approved_disapproved_by=wf_val("approved/disapprovedby"),
                    remarks=wf_val("approved/disapproved remarks"),
                    inserted_on=wf_val("insertedon"),
                    updated_on=wf_val("updatedon"),
                )
            )

    # Capture Disapproved Details text fields when populated
    for key in (
        "tl approved by",
        "tl approved on",
        "tl approval remarks",
        "tl reject remarks",
        "account approved by",
        "account approved on",
        "account approval remarks",
        "account reject remarks",
        "hod approved by",
        "hod approved on",
        "hod approval remarks",
        "hod reject remarks",
        "director approved by",
        "director approved on",
        "director approval remarks",
        "director reject remarks",
    ):
        if key in pairs:
            record.disapproved_details[key] = pairs[key]

    return record


_EDIT_LINK_SELECTOR = "a[href*='CashPayVouchers.aspx']"


def navigate_to_cash_pay_vouchers(page: Any, cfg: AppConfig, inspect_dom: bool = False) -> None:
    """Open the Cash Payment voucher list the way a user does.

    CashPayVouchers.aspx cannot be opened by URL. Requesting it directly returns
    "The resource cannot be found." -- the page is only served once the Finance
    module (DesireIERP/General/Default.aspx) has established the server-side
    module context for the session.

    The real path, taken from the walkthrough recording, is:
        Default.aspx -> sidebar ACCOUNT ENTRY -> Cash Payment -> Edit
    where "Edit" is the anchor whose href is CashPayVouchers.aspx.
    """
    if "Default.aspx" not in page.url:
        logger.info("Opening Finance module: %s", cfg.erp.finance_default_url)
        page.goto(cfg.erp.finance_default_url, wait_until="networkidle")

    if "Login.aspx" in page.url:
        raise ERPNavigationError("Session redirected to Login.aspx before opening the Finance module.")

    logger.info("Navigating sidebar: ACCOUNT ENTRY > Cash Payment > Edit")

    # 1. Expand ACCOUNT ENTRY (a no-op if it is already open).
    account_entry = find_first_visible_locator(
        page,
        [
            "a:has-text('ACCOUNT ENTRY')",
            "span:has-text('ACCOUNT ENTRY')",
            "text=ACCOUNT ENTRY",
        ],
        timeout_ms=8000,
    )
    if account_entry is None:
        dump = capture_dom_inventory(page, "sidebar_missing", cfg.paths.logs_dir)
        raise ERPNavigationError(
            f"Could not find the ACCOUNT ENTRY menu on {page.url}. Inspect {dump}."
        )
    click_postback(account_entry, "the ACCOUNT ENTRY menu", timeout_ms=cfg.erp.navigation_timeout_ms)
    wait_visible(page, "a:text-is('Cash Payment'), a:has-text('Cash Payment')", 10000)

    # 2. Expand Cash Payment to reveal New / Edit / PENDING FROM ... items.
    cash_payment = find_first_visible_locator(
        page,
        [
            "a:text-is('Cash Payment')",
            "a:has-text('Cash Payment')",
            "text=Cash Payment",
        ],
        timeout_ms=8000,
    )
    if cash_payment is None:
        dump = capture_dom_inventory(page, "cash_payment_menu_missing", cfg.paths.logs_dir)
        raise ERPNavigationError(
            f"Could not find the 'Cash Payment' menu under ACCOUNT ENTRY. Inspect {dump}."
        )
    click_postback(cash_payment, "the Cash Payment menu", timeout_ms=cfg.erp.navigation_timeout_ms)
    # The submenu link sits in the DOM even while collapsed, so wait for it to
    # be ON SCREEN. Clicking a hidden link just burns the click's whole timeout.
    if not wait_visible(page, _EDIT_LINK_SELECTOR, 10000):
        logger.warning("Cash Payment submenu did not open; expanding it again.")
        click_postback(cash_payment, "the Cash Payment menu", timeout_ms=cfg.erp.navigation_timeout_ms)
        wait_visible(page, _EDIT_LINK_SELECTOR, 10000)

    # 3. Click the submenu entry that actually points at CashPayVouchers.aspx.
    #    Matching on href rather than the word "Edit" keeps this working if the
    #    label is ever renamed.
    edit_link = page.locator(_EDIT_LINK_SELECTOR).first
    try:
        if edit_link.count() == 0:
            edit_link = page.locator("a:text-is('Edit')").first
        click_and_navigate(page, edit_link, "Cash Payment > Edit", cfg.erp.navigation_timeout_ms)
    except Exception as exc:
        dump = capture_dom_inventory(page, "cash_payment_edit_missing", cfg.paths.logs_dir)
        raise ERPNavigationError(
            f"Could not click Cash Payment > Edit ({exc}). Inspect {dump}."
        ) from exc

    # Poll rather than glance: when iERP is slow the click returns before the
    # new page is there, and a single check would call a working run a failure.
    if not wait_for_url_contains(page, "CashPayVouchers.aspx", cfg.erp.navigation_timeout_ms):
        dump = capture_dom_inventory(page, "cash_pay_vouchers_not_reached", cfg.paths.logs_dir)
        raise ERPNavigationError(
            f"Expected CashPayVouchers.aspx but landed on {describe_page(page)}. "
            f"iERP may be slow or unreachable from this machine. Inspect {dump}."
        )

    if "cannot be found" in page.title().lower():
        raise ERPNavigationError(
            "CashPayVouchers.aspx returned 'The resource cannot be found.' "
            "The Finance module context was not established for this session."
        )

    logger.info("Cash Payment voucher list open: %s", page.url)
    if inspect_dom:
        capture_dom_inventory(page, "cash_pay_vouchers", cfg.paths.logs_dir)


def _set_filter_date(page: Any, label_pattern: str, date_str: str) -> bool:
    """Locate a date input following a label cell like 'Date (From):' and set its value."""
    locator = page.locator(
        f"xpath=//td[contains(normalize-space(.), '{label_pattern}')]/following-sibling::td[1]//input[@type='text']"
    ).first
    try:
        if locator.count() > 0 and locator.is_visible(timeout=2000):
            locator.evaluate(
                """(el, val) => {
                    el.removeAttribute('readonly');
                    el.value = val;
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                }""",
                date_str,
            )
            return True
    except Exception:
        pass
    return False


def match_employee_option(options: list[tuple[str, str]], wanted: str) -> tuple[str, str] | None:
    """Pick one entry of iERP's Name/EmpId dropdown ("ABHISHEK GAUTAM - 2572").

    `wanted` may be the ERP code ("2572"), the full option text, or the name.
    Code is matched exactly; a name must match exactly (case/space-insensitive)
    or be contained in exactly one option. Returns (value, text) or None.
    """
    w = " ".join((wanted or "").split()).lower()
    if not w:
        return None
    real = [(v, " ".join(t.split())) for v, t in options if t.strip().lower().strip("<> ") not in ("all", "select", "")]

    def code_of(text: str) -> str:
        m = re.search(r"-\s*(\d+)\s*$", text)
        return m.group(1) if m else ""

    if w.isdigit():
        hits = [o for o in real if code_of(o[1]) == w]
        return hits[0] if len(hits) == 1 else None
    exact = [o for o in real if o[1].lower() == w or re.sub(r"\s*-\s*\d+$", "", o[1]).lower() == w]
    if len(exact) == 1:
        return exact[0]
    partial = [o for o in real if w in o[1].lower()]
    return partial[0] if len(partial) == 1 else None


_EMP_OPTIONS_JS = "el => Array.from(el.options).map(o => [o.value, o.text.trim()])"


def read_employee_options(page: Any) -> list[tuple[str, str]]:
    """Every entry of the list page's Name dropdown (ddlEmpId), as (value, text).
    Empty when the page has no such filter."""
    emp = page.locator("select[id$='ddlEmpId']").first
    if not emp.count():
        return []
    return [tuple(o) for o in emp.evaluate(_EMP_OPTIONS_JS)]


def _no_single_match_message(options: list[tuple[str, str]], wanted: str) -> str:
    """Explain why `wanted` did not pick exactly one person, listing the people
    who actually look like it. Several staff share a name (iERP has two
    "ABHISHEK VERMA"), so the namesakes must be shown before any looser match -
    they are what the user has to tell apart, using the code after the name.
    """
    w = " ".join((wanted or "").split()).lower()
    real = [" ".join(t.split()) for _, t in options if t.strip().lower().strip("<> ") not in ("all", "select", "")]
    same_name = [t for t in real if w and w in t.lower()]
    if len(same_name) > 1:
        return (
            f"'{wanted}' matches {len(same_name)} people in iERP's Name list: {', '.join(same_name)}. "
            "Enter the ERP code (the number after the name) to pick one."
        )
    looser = [t for t in real if t not in same_name and any(p in t.lower() for p in w.split() if len(p) > 2)]
    near = (same_name + looser)[:8]
    return (
        f"Employee '{wanted}' was not found in iERP's Name list. "
        + (f"Close matches: {', '.join(near)}. " if near else "")
        + "Enter the ERP code (the number after the name), e.g. 2572."
    )


def select_employee(page: Any, cfg: AppConfig, employee: str | None) -> str:
    """Set the list page's employee dropdown (ddlEmpId): <ALL> when `employee` is
    blank, else the one matching employee. Returns the chosen option text.
    Raises ERPNavigationError listing close matches if none/several match."""
    emp = page.locator("select[id$='ddlEmpId']").first
    if not emp.count():
        if employee:
            dump = capture_dom_inventory(page, "employee_filter_missing", cfg.paths.logs_dir)
            raise ERPNavigationError(f"Employee filter not found on {page.url}. Inspect {dump}.")
        return ""
    options = [tuple(o) for o in emp.evaluate(_EMP_OPTIONS_JS)]
    # Keep the UI's dropdown current for free: this is the same list iERP shows,
    # already loaded. A cache failure must never stop a verification run.
    try:
        from modules.employee_directory import save as _cache_employees

        _cache_employees(cfg, options)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not cache the employee list: %s", exc)

    if employee and employee.strip():
        hit = match_employee_option(options, employee)
        if hit is None:
            raise ERPNavigationError(_no_single_match_message(options, employee))
        value, text = hit
    else:
        value, text = options[0] if options else ("", "")
    if emp.input_value() != value:
        emp.select_option(value=value)
        page.wait_for_load_state("networkidle")
    logger.info("Employee filter: %s", text or "<ALL>")
    return text


def filter_vouchers(
    page: Any,
    cfg: AppConfig,
    from_date: str | None = None,
    till_date: str | None = None,
    voucher_no: str | None = None,
    inspect_dom: bool = False,
    employee: str | None = None,
) -> list[VoucherSummary]:
    """Filter CashPayVouchers.aspx with Export to Excel unchecked and parse grid results."""
    navigate_to_cash_pay_vouchers(page, cfg, inspect_dom=inspect_dom)

    # Ensure Export to Excel checkbox stays unchecked so the HTML grid renders
    export_cb = page.locator(
        "xpath=//label[contains(normalize-space(.), 'Export to Excel')]/preceding-sibling::input[@type='checkbox'][1] | "
        "//td[contains(normalize-space(.), 'Export to Excel')]//input[@type='checkbox']"
    ).first
    try:
        if export_cb.count() > 0 and export_cb.is_checked():
            export_cb.uncheck()
    except Exception:
        pass

    select_employee(page, cfg, employee)

    if from_date:
        if not _set_filter_date(page, "Date (From)", from_date):
            logger.warning("Could not set Date (From) input; verify DOM inventory.")
    if till_date:
        if not _set_filter_date(page, "Date (Till)", till_date):
            logger.warning("Could not set Date (Till) input; verify DOM inventory.")

    if voucher_no:
        vno_input = page.locator(
            "xpath=//td[contains(normalize-space(.), 'Voucher No')]/following-sibling::td[1]//input[@type='text']"
        ).first
        if vno_input.count() > 0 and vno_input.is_visible(timeout=2000):
            vno_input.fill(voucher_no)

    filter_btn = find_first_visible_locator(
        page,
        [
            "input[type='submit'][value='Filter']",
            "input[type='button'][value='Filter']",
            "button:has-text('Filter')",
        ],
        timeout_ms=3000,
    )
    if filter_btn is None:
        dump = capture_dom_inventory(page, "filter_button_missing", cfg.paths.logs_dir)
        raise ERPNavigationError(f"Could not find Filter button on CashPayVouchers.aspx. Inspect {dump}.")

    click_and_navigate(page, filter_btn, "the Filter button", cfg.erp.navigation_timeout_ms)

    if inspect_dom:
        capture_dom_inventory(page, "cash_pay_vouchers_filtered", cfg.paths.logs_dir)

    summaries = parse_voucher_list_html(read_stable_content(page), base_url=page.url)
    logger.info("Found %d voucher(s) in CashPayVouchers grid", len(summaries))
    return summaries


def fetch_single_voucher_detail(
    page: Any,
    cfg: AppConfig,
    voucher_id: str,
    inspect_dom: bool = False,
    voucher_url: str = "",
) -> VoucherRecord:
    """Open a voucher's detail page and parse header, line items and workflow.

    Prefers `voucher_url` -- the href taken from the grid row -- because it is the
    URL iERP itself produced, including the correct module path segment. Building
    the URL from settings is only a fallback.
    """
    target_url = voucher_url or (
        f"{cfg.erp.cash_pay_voucher_detail_url}?CashPayVoucherId={voucher_id}"
    )
    logger.info("Opening voucher detail page: %s", target_url)
    page.goto(target_url, wait_until="networkidle")

    if "Login.aspx" in page.url:
        raise ERPNavigationError("Session expired while opening CashPayVoucher.aspx.")

    if inspect_dom:
        capture_dom_inventory(page, f"voucher_{voucher_id}", cfg.paths.logs_dir)

    record = parse_voucher_detail_html(
        html=read_stable_content(page),
        voucher_id=voucher_id,
        source_url=page.url,
        default_view_upload_base=cfg.erp.view_upload_files_url,
    )
    logger.info(
        "Parsed voucher %s (%s): %d line item(s)",
        record.voucher_no or voucher_id,
        voucher_id,
        len(record.line_items),
    )
    return record


def _wait_for_grid_change(
    page: Any, before_ids: list[str], timeout_ms: int, list_parser: Any = None
) -> list[VoucherSummary] | None:
    """After clicking a pager link, wait until the grid shows different rows.

    The pager fires an ASP.NET __doPostBack. Reading the HTML straight after the
    click can still return the OLD page (the postback has not started yet), which
    looks like "no new vouchers" and silently ends pagination at 50. Polling for
    a changed row list works for full postbacks and UpdatePanel refreshes alike.
    Returns the new page's rows, or None on timeout.
    """
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        try:
            rows = (list_parser or parse_voucher_list_html)(read_stable_content(page), base_url=page.url)
        except Exception:  # noqa: BLE001 - page mid-navigation; try again
            rows = None
        if rows is not None and [r.voucher_id for r in rows] != before_ids:
            return rows
        page.wait_for_timeout(300)
    return None


def fetch_voucher_detail_isolated(
    page: Any, cfg: AppConfig, summary: VoucherSummary, inspect_dom: bool = False
) -> tuple[VoucherRecord, str]:
    """Open one voucher's detail page. Never raises: on failure returns the grid-row
    data as a fallback record plus the error, so one bad voucher can't stop the run.
    The browser is left ON the detail page, so attachments can be fetched next
    without loading it a second time."""
    try:
        detail = retry_on_network_error(
            f"Voucher {summary.voucher_no or summary.voucher_id}",
            lambda: fetch_single_voucher_detail(
                page,
                cfg,
                summary.voucher_id,
                inspect_dom=inspect_dom,
                voucher_url=summary.voucher_url,
            ),
        )
        if not detail.voucher_no and summary.voucher_no:
            detail.voucher_no = summary.voucher_no
        return detail, ""
    except Exception as exc:
        logger.exception(
            "Failed retrieving voucher %s (%s): %s",
            summary.voucher_no,
            summary.voucher_id,
            exc,
        )
        fallback = VoucherRecord(
            voucher_id=summary.voucher_id,
            voucher_no=summary.voucher_no,
            source_url=summary.voucher_url,
            voucher_date=summary.voucher_date,
            employee_name=summary.employee_name,
            expense_group=summary.expense_group,
            total_amount=_parse_amount(summary.amount),
        )
        return fallback, str(exc)


def fetch_vouchers_bulk(
    page: Any,
    cfg: AppConfig,
    from_date: str | None = None,
    till_date: str | None = None,
    max_pages: int = 50,
    max_vouchers: int | None = None,
    inspect_dom: bool = False,
    progress: Any = None,
    fetch_details: bool = True,
    filter_fn: Any = None,
    list_parser: Any = None,
    employee: str | None = None,
) -> tuple[list[VoucherSummary], list[tuple[VoucherRecord, str]]]:
    """Retrieve paginated voucher summaries and individual VoucherRecords with error isolation.

    `filter_fn` / `list_parser` select the voucher kind: the defaults are the Cash
    Payment page; tour vouchers pass erp.fetch_tour_vouchers' equivalents. Both
    grids are ASP.NET GridViews with the same pager, so paging is shared.

    Returns:
        (summaries, [(voucher_record, error_message), ...])
    """
    all_summaries: list[VoucherSummary] = []
    seen_ids: set[str] = set()

    parse_list = list_parser or parse_voucher_list_html
    initial_summaries = (filter_fn or filter_vouchers)(
        page,
        cfg,
        from_date=from_date,
        till_date=till_date,
        inspect_dom=inspect_dom,
        employee=employee,
    )
    for item in initial_summaries:
        if item.voucher_id not in seen_ids:
            seen_ids.add(item.voucher_id)
            all_summaries.append(item)

    # Handle ASP.NET GridView pagination if numeric or Next page links exist
    current_page = 1
    capped_early = False
    while current_page < max_pages:
        next_page_num = current_page + 1
        next_link = find_first_visible_locator(
            page,
            [
                f"a[href*='Page${next_page_num}']",
                "a[href*='Page$Next']",
                "a:has-text('Next')",
            ],
            timeout_ms=1200,
        )
        if next_link is None:
            break

        # Stop early once the caller already has the vouchers it asked for.
        # Without this, --max-vouchers 2 would still walk every page of the grid.
        if max_vouchers is not None and len(all_summaries) >= max_vouchers:
            logger.info(
                "Reached the requested cap of %d voucher(s); skipping remaining pages.",
                max_vouchers,
            )
            capped_early = True
            break

        logger.info("Navigating to voucher list page %d", next_page_num)
        before_ids = [s.voucher_id for s in parse_list(read_stable_content(page), base_url=page.url)]
        click_postback(next_link, f"voucher list page {next_page_num}", timeout_ms=cfg.erp.navigation_timeout_ms)
        page_summaries = _wait_for_grid_change(
            page, before_ids, min(cfg.erp.navigation_timeout_ms, 20000), list_parser=parse_list
        )
        if page_summaries is None:
            logger.warning("Voucher list page %d did not load in time; stopping pagination.", next_page_num)
            break
        added = 0
        for item in page_summaries:
            if item.voucher_id not in seen_ids:
                seen_ids.add(item.voucher_id)
                all_summaries.append(item)
                added += 1
        if added == 0:
            break
        current_page = next_page_num

    emit = progress or (lambda _m: None)
    in_grid = len(all_summaries)
    if max_vouchers is not None and in_grid > max_vouchers:
        # Pages after the cap are not walked, so the grid may hold even more.
        more = "+" if capped_early else ""
        all_summaries = all_summaries[:max_vouchers]
        emit(
            f"Found {in_grid}{more} voucher(s) in the iERP grid for this date range; "
            f"checking the first {max_vouchers} (Max vouchers)."
        )
    else:
        emit(f"Found {in_grid} voucher(s) in the iERP grid.")
    total = len(all_summaries)
    results: list[tuple[VoucherRecord, str]] = []
    if not fetch_details:
        # Caller opens each voucher itself (one visit for header + attachments).
        return all_summaries, results
    emit("Opening each voucher page...")
    for n, summary in enumerate(all_summaries, start=1):
        if n % 10 == 0 or n == total:
            emit(f"Opened {n}/{total} voucher pages.")
        results.append(fetch_voucher_detail_isolated(page, cfg, summary, inspect_dom=inspect_dom))

    return all_summaries, results
