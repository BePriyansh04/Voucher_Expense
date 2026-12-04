# Phase 1: Desire iERP Technical Discovery Report

**Client:** Desire Energy Solutions Pvt. Ltd.  
**Target System:** Desire iERP (`https://ierp.desireenergy.in`, ASP.NET WebForms, Delta Infosoft Pvt. Ltd.)  
**Source Evidence:** Screen recordings `Voucher_(1).mp4` and `Voucher_Extract_(1).mp4`  
**Selected Integration Approach:** **Option 2 — Browser Automation (Playwright in Python)** (Confirmed: no official Desire iERP API exists.)

---

## 1. Confirmed ERP Workflow & URLs

1. **Login Mechanism (`https://ierp.desireenergy.in/allinone/Login.aspx`)**
   - ASP.NET WebForms authentication form.
   - Required inputs:
     - `Username` (numeric employee code, e.g., `2154`)
     - `Password`
     - `Company` (e.g., `DESIRE ENERGY SOLUTIONS PVT LTD`)
     - `Year` (financial year, e.g., `2026-27`)
   - Submit control: `Sign In` button.
   - No CAPTCHA or MFA step observed in the standard login flow.

2. **Dashboard / Module Launcher (`https://ierp.desireenergy.in/allinone/Dashboard/Dashboard.aspx?...`)**
   - Displays module tiles (`Finance`, `FMSC`, `Account`, `Inventory`, etc.).
   - Clicking **`Finance`** opens `https://ierp.desireenergy.in/DesireERP/General/Default.aspx`.

3. **Voucher List Navigation (`https://ierp.desireenergy.in/DesireERP/General/CashPayVouchers.aspx`)**
   - Left sidebar path: **`ACCOUNT ENTRY` → `Cash Payment` → `Edit`**.
   - Other visible sidebar queues/menus (scope to be confirmed with Finance):
     - Under `Cash Payment`: `New`, `Edit`, `PENDING FROM T.L.`, `PENDING FROM A.H.`, `SUPPORTING DOCUMENT`, `PENDING FROM HOD`, `PENDING FROM DIRECTOR`.
     - Under `ACCOUNT ENTRY`: `Advance Request`, `Tour Expense`, `General Voucher`, `Payment Requisition`, `Voucher Payment Entry`, `Suspected Voucher List`, `Supporting Documents`, `Site Expense`, `Contract Bill Payment`.

4. **Voucher Retrieval & Filtering (`CashPayVouchers.aspx`)**
   - Filter controls include `Date (From)` / `Date (Till)` (format `dd-MMM-yyyy`, e.g., `26-Nov-2026`), `Submission Date`, `Voucher No`, `Company`, `Project`, `Name`, `Debit/Credit`, `Expense Group`, `Status`, `Show Unapproved & Disapproved Vouchers`, `Send/Receive/Disapprove/Approve Date`, and `Export to Excel`.
   - **Important Discovery:**
     - Checking `Export to Excel` and clicking `Filter` downloads `CashPayMentVoucher.xls` (tabular data only—no attachment links).
     - Clicking **`Filter`** with **`Export to Excel` UNCHECKED** loads the interactive voucher grid (`CASH PAYMENT (List)`), which exposes direct links to each voucher and its attachments.
   - Grid columns observed:
     - Expand `+` toggle (shows inline sub-grid: `Expense Group Name`, `Expense SubGroup Name`, `Vehicle Number`, `Supporting Doc`, `Supporting Bill`, `Self Declaration`, `Remarks`, `Amount`)
     - `Voucher No` (hyperlink, e.g., `GPV/15072/26-27`)
     - `Date`, `Name`, `Dept. Name`, `Expense Group`, `Amount`, `InsertedOn`, `Status`, `Status Date`, `View History`

5. **Individual Voucher Details (`https://ierp.desireenergy.in/DesireERP/General/CashPayVoucher.aspx?voucherId=<UUID>`)**
   - Clicking `Voucher No` navigates to `CashPayVoucher.aspx?voucherId=<UUID>` (e.g., `059c1eda-20c1-47d8-abff-86e4be05d8f2`).
   - **Header fields:** `Voucher Type`, `Expense Group`, `Submission Date`, `Voucher No`, `Project`, `Date`, `Name` (`<EmpID> - <EmpName>`, e.g., `1962 - Ajay Kumar Yadav`), `Debit/Credit (Amount)`.
   - **`Cash Payment Lines` table (multi-line-item support confirmed):**
     - `No.` (line-item sequence number: `1`, `2`, ...)
     - `Date`, `Expense GroupName`, `Expense SubGroupName`, `Amt Before GST`, `SGST Amount`, `CGST Amount`, `IGST Amount`, `Amount`, `Remarks`, `Supporting Doc Submitted` (`Yes`/`No`)
   - **`Disapproved Details`:** Approval/Rejection status & remarks for TL, Account, HOD, Director.
   - **`Voucher Details`:** Workflow audit log (`Ln. No.`, `Voucher Type`, `Action`, `Approved/Disapproved`, `Approved/DisapprovedOn`, `Approved/DisapprovedBy`, `Approved/Disapproved Remarks`, `InsertedOn`, `UpdatedOn`).

6. **Supporting Document Access & Download (`https://ierp.desireenergy.in/DesireERP/General/ViewUploadFiles.aspx?recordId=<voucherId>`)**
   - Bottom toolbar on `CashPayVoucher.aspx` has a **`View`** icon calling `javascript:ViewUploadFiles(popup,'ViewUploadFiles.aspx?recordId=<voucherId>')`.
   - Opens the **`Uploaded Files`** modal/page containing a grid (`gvMain`) with columns:
     - `No.` (`1`, `2`, ...)
     - `File Name` (original uploaded filename, e.g., `ManPower Bill Nov .pdf`, `WhatsApp Image 2026-11-26 at 19.19.22.jpeg`)
     - `View` link
     - `Uploaded On`, `Uploaded By`
   - Clicking a file triggers an ASP.NET `__doPostBack('gvMain$ctlXX$btnSelect','')` (or `View` action) that downloads the file as `<voucherId>-<No>.<ext>`.
   - **Document characteristics observed:** Supporting files include scanned handwritten vouchers (PDFs containing scanned images) and WhatsApp photos (JPEG/PNG), confirming the need for multimodal Gemini Vision + PDF/image handling.

---

## 2. Unique Identifiers & Data Relationships

- **Unique Voucher UUID:** `voucherId` query parameter (GUID, e.g., `059c1eda-20c1-47d8-abff-86e4be05d8f2`) + human-readable `Voucher No` (`GPV/15072/26-27`).
- **Unique Line-Item Key:** Composite `(voucherId, line_no)` from the `Cash Payment Lines` table (`No.` column).
- **Unique Attachment Key:** Composite `(voucherId, attachment_no, sha256_hash)` from `ViewUploadFiles.aspx?recordId=<voucherId>` paired with original `File Name` and `Uploaded On`.
- **Note:** Attachments are linked at the voucher level (`recordId=<voucherId>`); every line item under a voucher shares visibility of that voucher's attachment list while preserving exact `(voucherId, line_no)` relationships.

---

## 3. Recommended Next Step (Phase 2: Single-Voucher POC)

Before building bulk extraction or AI processing, build and test a minimal **Phase 2 Proof of Concept** using Playwright (`erp/login.py` + single-voucher POC script) that:
1. Logs into `https://ierp.desireenergy.in/allinone/Login.aspx` using `.env` credentials.
2. Navigates to `Finance` → `CashPayVouchers.aspx`, filters a date range (with `Export to Excel` unchecked).
3. Opens one voucher (`CashPayVoucher.aspx?voucherId=...`), extracts its header, `Cash Payment Lines`, `Disapproved Details`, and `Voucher Details` to JSON.
4. Opens `ViewUploadFiles.aspx?recordId=<voucherId>`, captures the table metadata (original filename, `Uploaded On`), downloads every attachment into `downloaded_data/supporting_documents/<Voucher_No_or_ID>/`, and computes SHA-256 hashes.
