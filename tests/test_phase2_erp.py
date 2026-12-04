"""Unit tests for Phase 2 configuration, ERP HTML parsing, and attachment helpers."""

from __future__ import annotations

from pathlib import Path

from config import load_config
from erp.fetch_attachments import (
    compute_sha256,
    parse_uploaded_files_html,
    sanitize_filename,
    sanitize_folder_name,
)
from erp.fetch_vouchers import (
    extract_voucher_id_from_href,
    parse_voucher_detail_html,
    parse_voucher_list_html,
)


def test_load_config_masks_secrets(tmp_path: Path, monkeypatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "ERP_USERNAME=2154\n"
        "ERP_PASSWORD=super_secret_pw\n"
        "GEMINI_API_KEY=AIzaFakeSecretKey\n"
        "ENABLE_GEMINI_API=false\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("ERP_USERNAME", raising=False)
    monkeypatch.delenv("ERP_PASSWORD", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    cfg = load_config(env_path=env_file)

    assert cfg.erp.username == "2154"
    assert cfg.erp.password == "super_secret_pw"
    assert "super_secret_pw" not in repr(cfg.erp)
    assert "AIzaFakeSecretKey" not in repr(cfg.gemini)
    assert cfg.gemini.enabled is False


def test_parse_voucher_list_html() -> None:
    html = """
    <html><body>
      <table>
        <tr>
          <th></th><th>Print</th><th>Voucher No</th><th>Date</th><th>Name</th>
          <th>Dept. Name</th><th>Expense Group</th><th>Amount</th><th>InsertedOn</th>
          <th>Status</th><th>Status Date</th><th>History</th>
        </tr>
        <tr>
          <td>+</td>
          <td>Print Report</td>
          <td><a href="CashPayVoucher.aspx?CashPayVoucherId=059c1eda-20c1-47d8-abff-86e4be05d8f2">GPV/15072/26-27</a></td>
          <td>27 Nov 2026</td>
          <td>Ajay Kumar Yadav</td>
          <td>O&amp;M UPC SWSM Varanasi</td>
          <td>Operation &amp; Maintenance</td>
          <td>1,200.00</td>
          <td>27 Nov 2026 10:35 AM</td>
          <td>Send</td>
          <td>27 Nov 2026</td>
          <td>View History</td>
        </tr>
      </table>
    </body></html>
    """
    rows = parse_voucher_list_html(
        html, base_url="https://ierp.desireenergy.in/DesireIERP/General/CashPayVouchers.aspx"
    )
    assert len(rows) == 1
    assert rows[0].voucher_id == "059c1eda-20c1-47d8-abff-86e4be05d8f2"
    assert rows[0].voucher_no == "GPV/15072/26-27"
    assert rows[0].employee_name == "Ajay Kumar Yadav"
    assert rows[0].amount == "1,200.00"
    assert rows[0].status == "Send"


_DETAIL_URL = (
    "https://ierp.desireenergy.in/DesireIERP/General/CashPayVoucher.aspx"
    "?CashPayVoucherId=059c1eda-20c1-47d8-abff-86e4be05d8f2"
)


def test_wrong_view_page_name_is_not_used() -> None:
    """ViewUploadFiles.aspx (no "ed") does not exist on iERP; fall back to the voucher page."""
    html = "<a href=\"ViewUploadFiles.aspx?recordId=059c1eda-20c1-47d8-abff-86e4be05d8f2\">View</a>"
    record = parse_voucher_detail_html(
        html, voucher_id="059c1eda-20c1-47d8-abff-86e4be05d8f2", source_url=_DETAIL_URL
    )
    assert record.view_upload_files_url == _DETAIL_URL


def test_parse_voucher_detail_html_multiple_lines() -> None:
    html = """
    <html><body>
      <table>
        <tr>
          <td>Voucher Type:</td><td><select><option selected>GENERAL</option></select></td>
          <td>Expense Group:</td><td><select><option selected>Operation &amp; Maintenance</option></select></td>
          <td>Submission Date:</td><td><input type="text" value="27-Nov-2026" /></td>
        </tr>
        <tr>
          <td>Voucher No:</td><td><input type="text" value="GPV/15072/26-27" /></td>
          <td>Project:</td><td><select><option selected>O&amp;M UPC SWSM Varanasi</option></select></td>
          <td>Date:</td><td><input type="text" value="27-Nov-2026" /></td>
        </tr>
        <tr>
          <td>Name:</td><td><input type="text" value="1962 - Ajay Kumar Yadav" /></td>
          <td>Debit/Credit (Amount):</td><td><input type="text" value="1,500.00" /></td>
        </tr>
      </table>

      <table>
        <tr>
          <th>No.</th><th>Date</th><th>Expense GroupName</th><th>Expense SubGroupName</th>
          <th>Amt Before GST</th><th>SGST Amount</th><th>CGST Amount</th><th>IGST Amount</th>
          <th>Amount</th><th>Remarks</th><th>Supporting Doc Submitted</th>
        </tr>
        <tr>
          <td>1</td><td>26-Nov-2026</td><td>Operation &amp; Maintenance</td><td>Wages &amp; Labour Hiring Charge</td>
          <td>1200</td><td>0</td><td>0</td><td>0</td><td>1200</td><td>PVC Pipe Leakage Repair</td><td>No</td>
        </tr>
        <tr>
          <td>2</td><td>26-Nov-2026</td><td>Operation &amp; Maintenance</td><td>Consumable Material Expenses</td>
          <td>254.24</td><td>22.88</td><td>22.88</td><td>0</td><td>300.00</td><td>PVC coupler</td><td>Yes</td>
        </tr>
      </table>

      <table>
        <tr>
          <th>Ln. No.</th><th>Voucher Type</th><th>Action</th><th>Approved/Disapproved</th>
          <th>Approved/DisapprovedOn</th><th>Approved/DisapprovedBy</th>
          <th>Approved/Disapproved Remarks</th><th>InsertedOn</th><th>UpdatedOn</th>
        </tr>
        <tr>
          <td>1</td><td>Cash</td><td>Voucher Send</td><td>Open</td>
          <td>27-11-2026 10:35:53</td><td>Ajay Kumar</td><td></td>
          <td>27-11-2026 10:35:53</td><td>27-11-2026 10:35:53</td>
        </tr>
      </table>

      Attach document here :
      <a id="ctl00_ContentPlaceHolder1_hlViewUploadedFiles"
         href="javascript:void(window.open('ViewUploadedFiles.aspx?recordId=059c1eda-20c1-47d8-abff-86e4be05d8f2&amp;parent=CashPayVoucher.aspx','popup'))">View</a>
    </body></html>
    """
    record = parse_voucher_detail_html(
        html,
        voucher_id="059c1eda-20c1-47d8-abff-86e4be05d8f2",
        source_url=_DETAIL_URL,
    )

    assert record.voucher_no == "GPV/15072/26-27"
    assert record.employee_id == "1962"
    assert record.employee_name == "Ajay Kumar Yadav"
    assert record.project_name == "O&M UPC SWSM Varanasi"
    assert record.total_amount == 1500.00
    # Live iERP: the view page is ViewUploadedFiles.aspx ("ed"), it needs the parent
    # parameter, and &amp; must be unescaped or iERP rejects the link.
    assert record.view_upload_files_url == (
        "https://ierp.desireenergy.in/DesireIERP/General/ViewUploadedFiles.aspx"
        "?recordId=059c1eda-20c1-47d8-abff-86e4be05d8f2&parent=CashPayVoucher.aspx"
    )
    assert len(record.line_items) == 2
    assert record.line_items[0].line_no == 1
    assert record.line_items[0].amount == 1200.0
    assert record.line_items[1].cgst_amount == 22.88
    assert record.line_items[1].sgst_amount == 22.88
    assert len(record.workflow_history) == 1
    assert record.workflow_history[0].approved_disapproved == "Open"


def test_parse_uploaded_files_html() -> None:
    html = """
    <table id="gvMain">
      <tr>
        <th>No.</th><th>File Name</th><th>View</th><th>Uploaded On</th><th>Uploaded By</th>
      </tr>
      <tr>
        <td>1</td>
        <td><a href="javascript:__doPostBack('gvMain$ctl02$btnSelect','')">ManPower Bill Nov .pdf</a></td>
        <td><a href="javascript:__doPostBack('gvMain$ctl02$lnkView','')">View</a></td>
        <td>27-11-2026 10:35:35</td>
        <td><a href="javascript:__doPostBack('gvMain$ctl02$lnkRemove','')">Remove</a></td>
      </tr>
      <tr>
        <td>2</td>
        <td><a href="javascript:__doPostBack('gvMain$ctl03$btnSelect','')">WhatsApp Image 2026-11-26 at 19.19.22.jpeg</a></td>
        <td><a href="javascript:__doPostBack('gvMain$ctl03$lnkView','')">View</a></td>
        <td>27-11-2026 10:35:42</td>
        <td><a href="javascript:__doPostBack('gvMain$ctl03$lnkRemove','')">Remove</a></td>
      </tr>
    </table>
    """
    items = parse_uploaded_files_html(html)
    assert len(items) == 2
    assert items[0].attachment_no == "1"
    assert items[0].original_filename == "ManPower Bill Nov .pdf"
    assert items[0].postback_target == "gvMain$ctl02$btnSelect"
    assert items[1].attachment_no == "2"
    assert items[1].original_filename == "WhatsApp Image 2026-11-26 at 19.19.22.jpeg"


def test_extract_voucher_id_and_file_helpers(tmp_path: Path) -> None:
    # iERP uses CashPayVoucherId; the legacy voucherId is still accepted.
    for param in ("CashPayVoucherId", "voucherId"):
        assert (
            extract_voucher_id_from_href(f"CashPayVoucher.aspx?{param}=059c1eda-20c1-47d8-abff-86e4be05d8f2")
            == "059c1eda-20c1-47d8-abff-86e4be05d8f2"
        )
    assert sanitize_filename('bill:1/2?.pdf') == "bill_1_2_.pdf"
    assert sanitize_folder_name("GPV/15072/26-27") == "GPV_15072_26-27"

    sample = tmp_path / "sample.bin"
    sample.write_bytes(b"desire-energy-test")
    assert len(compute_sha256(sample)) == 64
