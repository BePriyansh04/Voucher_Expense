# Desire Energy — AI Expense Voucher Verification Agent

Pick a date range, and the agent logs in to **Desire iERP**, downloads every Cash Payment
Voucher in that range along with its supporting documents, checks them against the Desire
Energy Reimbursement Policy, and produces an Excel report with an
**APPROVE / DISAPPROVE / SUSPECT** recommendation per voucher line item — each row carrying a
clickable link straight to that voucher's supportings in iERP.

Built with Python, Playwright, Google Gemini (`google-genai`), SQLite, OpenPyXL, FastAPI and React.

> **Operating mode: recommendation only.** The agent **never** approves, rejects, or modifies
> anything inside Desire iERP. It reads, verifies, and reports. Finance decides.

---

## How it works

```text
 Date range  ──▶  iERP login  ──▶  CashPayVouchers.aspx (filter by date)
                                           │
                                           ▼
                            CashPayVoucher.aspx?voucherId=…   (header + line items)
                                           │
                                           ▼
                        ViewUploadFiles.aspx?recordId=…        (supporting documents)
                                           │
                                           ▼
          Gemini Vision reads each supporting  ──▶  policy checks (Annexure 1 & 2)
                                           │
                                           ▼
             APPROVE / DISAPPROVE / SUSPECT  ──▶  Voucher_Verification_Report.xlsx
```

**SUSPECT** is the "cannot tell" verdict — an unreadable scan, a missing approval note, an
amount that does not reconcile. Those are the rows a human should look at first.

### The decision rules

Every rule comes from the Desire Energy Reimbursement Policy, transcribed in
`modules/master_rules.py` and materialised as `master/Expense_Rules_Master.xlsx`:

- **Annexure 1** — for each Expense Group / Subgroup: which supporting documents are
  mandatory, whether payment proof is required, whether a bill is required, and any extra
  instruction (GPS photo, HOD approval, the ₹2,000 approval threshold, the ₹5,000
  sealed-invoice exemption, and so on).
- **Annexure 2** — which team (Project / Admin / MMC / HO) is entitled to claim which
  expense group at all.

Edit the workbook to change a rule; the code reads it at runtime. `--generate-master-only`
regenerates it from the policy baked into the source.

---

## Project layout

```text
AI_Expense_Voucher_Agent/
├── main.py                         # CLI + run_verification(), the single pipeline entry point
├── config.py                       # .env & settings.json loader + logging
├── settings.json                   # Non-secret ERP URLs, paths, Gemini config
├── api/
│   └── server.py                   # FastAPI: start a run, poll progress, download the report
├── frontend/                       # React run screen (date range, live log, download)
├── erp/
│   ├── erp_client.py               # Playwright browser session & DOM capture
│   ├── login.py                    # iERP login + Finance module navigation
│   ├── fetch_vouchers.py           # Grid filtering, pagination, line-item parsing
│   └── fetch_attachments.py        # ViewUploadFiles.aspx downloads + SHA-256 hashing
├── modules/
│   ├── data_processor.py           # Line-item normalization
│   ├── ocr_engine.py               # Pillow + pytesseract OCR wrapper
│   ├── document_reader.py          # PDF (PyMuPDF) & image reader
│   ├── gemini_client.py            # google-genai structured JSON extraction
│   ├── ai_verifier.py              # Attachment analysis + caching orchestration
│   ├── master_rules.py             # Expense_Rules_Master.xlsx generator & loader
│   ├── duplicate_detector.py       # Confirmed vs. potential duplicate detection
│   ├── voucher_validator.py        # Deterministic policy checks (A–H)
│   ├── decision_engine.py          # APPROVE / DISAPPROVE / SUSPECT logic
│   └── excel_report.py             # Voucher_Verification_Report.xlsx builder
├── master/Expense_Rules_Master.xlsx
├── database/                       # SQLite incremental tracking & audit history
└── output/Voucher_Verification_Report.xlsx
```

---

## Setup (Windows PowerShell)

```powershell
# 1. Python dependencies
python -m pip install -r requirements.txt
python -m pip install -r requirements-api.txt   # FastAPI + Uvicorn, for the web UI

# 2. Playwright browser
python -m playwright install chromium

# 3. Credentials
Copy-Item .env.example .env
notepad .env
```

In `.env`:

- `ERP_USERNAME`, `ERP_PASSWORD`, `ERP_COMPANY`, `ERP_YEAR`.
- `GEMINI_API_KEY`, and set `ENABLE_GEMINI_API=true` **only after** company authorization to
  send supporting documents to the Gemini API. With it off, the agent still runs every
  deterministic policy check; it just cannot read the contents of a scan.
  `GEMINI_MODEL` defaults to `gemini-3.5-flash-lite` (fastest for bill reading), with
  `gemini-3.8-flash` and `gemini-3.6-flash` as fallbacks (`GEMINI_FALLBACK_MODELS`). Confirm key and model with
  `python main.py --check-gemini` (or the **Test Gemini** button); it sends no documents.
- How Gemini is used: each supporting document is sent with the voucher's lines and the
  Annexure 1 documents required for them. Gemini returns structured fields (amounts, dates,
  GSTIN, UTR, seal, GPS overlay, approvals), which Annexure 1 items the document satisfies,
  whether it relates to the claim, and any visible alteration. Gemini never decides the
  verdict: a missing requirement, irrelevant document or alteration sign raises SUSPECT for a
  reviewer; DISAPPROVE still needs a deterministic, evidenced breach. Results are cached per
  file hash + voucher context, so reruns do not re-bill unchanged documents.
- Speed and quota: a voucher's documents are read in parallel (`max_concurrency`, default 4;
  env `GEMINI_MAX_CONCURRENCY`). Overload (503) and per-minute limits are retried, waiting
  the delay Google asks for. A used-up daily quota is not retried: that model is skipped
  for the rest of the run and the next of `fallback_models` is used; once all are used up,
  remaining documents fail instantly as SUSPECT and are read on the next run. A free-tier
  key allows about 20 requests per model per day, far below one week of supportings
  (~250 files), so full runs need a billing-enabled key.
- Optional: install Tesseract OCR if handwritten vouchers need a local OCR hint.

```powershell
# 4. Frontend dependencies (once)
cd frontend
npm install
cd ..
```

---

## Running the web UI

Two terminals:

```powershell
# Terminal 1 - backend
python -m uvicorn api.server:app --host 127.0.0.1 --port 8000

# Terminal 2 - frontend
cd frontend
npm run dev
```

Open <http://127.0.0.1:5173>, pick **From date** and **Till date**, press **Run verification**.
The progress log shows each voucher as it is downloaded and checked; when it finishes, press
**Download Excel report**.

Notes:

- **One run at a time.** The pipeline drives a real browser session against iERP, so a second
  concurrent run is refused with a clear message.
- **The browser is visible by default** (`"headless": false` in `settings.json`) so you can
  watch it work and step in if iERP asks for anything unexpected. Tick *Log in manually* to
  sign in yourself when OTP or a captcha is involved.
- **No application login.** The server binds to `127.0.0.1` and is meant to run on the
  operator's own machine. Put it behind proper authentication before exposing it to anyone else.

---

## Running from the command line

The CLI runs exactly the same pipeline as the UI.

```powershell
# Last 7 days
python main.py

# Custom range
python main.py --from-date 01-Nov-2026 --till-date 27-Nov-2026

# Quick trial against a handful of vouchers
python main.py --from-date 26-Nov-2026 --till-date 27-Nov-2026 --max-vouchers 5

# Re-verify everything, ignoring the incremental cache
python main.py --from-date 01-Nov-2026 --till-date 27-Nov-2026 --force-reprocess

# Refresh master/Expense_Rules_Master.xlsx from the policy in source
python main.py --generate-master-only

# Tests
python -m pytest -v
```

Runs are **incremental**: a voucher whose ERP data, attachments and policy version are all
unchanged since the last run is skipped. `--force-reprocess` overrides that.

---

## The Excel report

`output/Voucher_Verification_Report.xlsx`, sheet **Voucher_Verification** — one row per
voucher line item, grouped into colour-banded sections:

| Section | Contents |
| --- | --- |
| ERP Original | Voucher no, employee, project, date, expense group/subgroup, GST breakup, amounts, status |
| **iERP Links** | **Supporting Documents Link** and **Voucher Link** — clickable, straight into iERP |
| Supporting Docs / AI Extraction | Filename, document type, vendor, bill no, dates, extracted amounts, readability, confidence |
| Validation Checks | Employee, project, expense group, subgroup, date, amount, supporting-document and duplicate checks |
| AI Recommendation | Final decision, reason, detected issues, uncertainties, required action |
| Human Review | Blank columns for Accounts to record their own decision |

A second sheet, **Attachments_Detail**, lists every supporting document individually with its
SHA-256 hash and extraction result.

Two things worth knowing:

- The **Supporting Documents Link** opens `ViewUploadFiles.aspx` in iERP, so you need an active
  iERP session in that browser. A row with no supportings shows a dash rather than a dead link.
- The **Human Review** columns are preserved across runs. If you record a decision and the
  report is regenerated, your entry is carried forward rather than overwritten.

---

## Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| UI shows "Is the backend running?" | Start Uvicorn in the other terminal. |
| 400 "ERP_USERNAME / ERP_PASSWORD not set" | Fill in `.env`, or tick *Log in manually*. |
| 409 "run already in progress" | Wait for the current run; only one iERP session at a time. |
| Report saved with a timestamp suffix | The target `.xlsx` was open in Excel. Close it and re-run. |
| Extraction columns empty, readability "Not Available" | Gemini is off. Set `ENABLE_GEMINI_API=true` once authorized. |
| Login timeouts | iERP is slow under load — raise `navigation_timeout_ms` in `settings.json`. |
