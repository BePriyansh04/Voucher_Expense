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

**Stop** appears while a run is queued or going. A queued run is dropped and never starts. A run already going has its browser killed on the spot, so it ends within a second or two even in the middle of a slow page load, and discards the lines it had checked - pressing **Run verification** again starts from the first voucher rather than resuming.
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

## Tour Expense vouchers (TA/DA Policy)

Pick **Tour Expense** on the run screen (or `python main.py --voucher-kind tour ...`).
The agent walks ACCOUNT ENTRY > Tour Expense > Edit (`WklyTourDetailTabulars.aspx`),
filters by Tour From/Till Date with EmpId set to `<ALL>`, opens each
`WklyTourDetailTabular.aspx` voucher and downloads its supportings from the same
`ViewUploadedFiles.aspx` popup as cash vouchers.

Each tour row is split into its amounts (fare/fuel, auto, lodging, DA, food,
other), each checked as its own line under group "Tour Expense", with line
numbers `row*10 + component` (e.g. row 2 lodging = 23). On top of checks A-H, a
ninth check **I. TA/DA Policy Verification** applies SOP DESPL/SOP/HR/168/00:

| Rule | Outcome |
|---|---|
| Personal vehicle above Rs 3.35/km (two-wheeler) or Rs 10/km (car) | FAIL |
| Personal vehicle without prior written HOD approval attached | FAIL (check G) |
| Lodging / DA+food over the cap for designation x city A/B/C (lodging + 12% GST) | FAIL, or SUSPECT if Expense Remarks give a justification |
| Lodging on a tour under 24 h; DA above half rate on a tour under 24 h | FAIL |
| Food bills on top of DA the same day | FAIL |
| Travel class above entitlement (e.g. air for an Executive) | FAIL, or SUSPECT with justification |
| Auto above Rs 500 | FAIL; Rs 200-500 needs UPI proof, up to Rs 200 a cash voucher |
| Payment proof missing on any bill (no Rs 5,000 sealed-invoice exemption) | FAIL (check G) |
| Claim filed more than 7 days after the tour | FAIL (check E) |
| Unknown designation, City Type higher than the named city, unexplained "Other" | SUSPECT |

Caps, rates and the Annexure 1 city list live in `master/TADA_Rules_Master.xlsx`
(created from the policy on first run); Accounts can edit it without a code change.
The report adds **Voucher Kind**, **Tour Details** and **TA/DA Policy Verification**
columns (N/A on cash lines).

## Checking one employee's vouchers

The run screen has an **Employee** picker holding iERP's own Name list (962
people at the time of writing). Leave it on **All employees**, or type a few
letters to narrow the list and pick someone.

Each entry carries the ERP code exactly as iERP shows it
(`ABHISHEK VERMA - 2833`), and choosing one sends that **code**, not the name.
That matters: 44 names in the list belong to more than one person - there are
two `ABHISHEK VERMA` and three `DINESH KUMAR` - so a name alone cannot say who
is meant.

From the command line, pass the code or an unambiguous name:

```powershell
python main.py --from-date 01-Dec-2026 --till-date 09-Dec-2026 --employee 2572
python main.py --voucher-kind tour --from-date 01-Dec-2026 --till-date 09-Dec-2026 --employee "Dinesh Kumar Koli"
```

If a name matches several people the run stops and lists them with their codes,
rather than checking the wrong person's claims:

```
'DINESH KUMAR' matches 5 people in iERP's Name list: DINESH KUMAR - 340,
DINESH KUMAR - 1804, DINESH KUMAR - 2243, DINESH KUMAR KOLI - 2472,
DINESH KUMAR SAIN - 2687. Enter the ERP code (the number after the name) to pick one.
```

The agent sets iERP's Name filter before pressing Filter, so the ERP returns
only that person's vouchers. That matters on busy ranges: the grid shows 50 per
page, so one person's older vouchers can sit pages deep.

**Where the list comes from.** Reading it needs a logged-in browser, so it is
cached in `employees.json` (ignored by git - it holds staff names) and never
fetched during a page load. Every verification run refreshes it for nothing,
because the agent already reads that dropdown to pick a person. **Update list**
on the run screen forces a re-read; it is queued on the same single worker as
the runs, so it waits for any verification in progress instead of opening a
second iERP session.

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

## Keeping the server and a laptop in step

The agent drives a real browser against iERP, so it is sensitive to things that
differ between a developer's machine and a server: how fast iERP answers, how
much memory Chromium gets, and which versions are installed. Those differences
caused a run to die in production with

```
TimeoutError: Locator.click: Timeout 45000ms exceeded ...
click action done - waiting for scheduled navigations to finish
```

while the same code passed locally. Four things keep the two in step.

**1. Versions are pinned.** `requirements.txt` uses `==`, not `>=`. Pinning
Playwright pins the Chromium it bundles, because the image installs the browser
for that exact release; the Dockerfile pins the Python patch release too. Change
a version deliberately, run the tests, then redeploy.

**2. Clicks never wait for iERP on their own.** Playwright's `click()` does not
return when the click lands - it then waits for the postback the click
scheduled, using the page's timeout. On a slow link that wait expires *inside*
`click()`, so the code's own retry and error handling never runs. Every click
that posts back goes through `click_postback` or `click_and_navigate`
(`erp/erp_client.py`), which hand the waiting back to the caller.

**3. The agent waits for what it actually needs, and polls.** iERP moves in two
steps - a reply, then a redirect by script - so a single look at the URL can
land between them and call a working login a failure. Logging in, reaching a
list page and opening a sidebar submenu all poll until the thing they need is
really there. The sidebar matters especially: collapsed submenu links stay in
the DOM, so "the Edit link exists" does not mean it can be clicked, and a fixed
pause after expanding the menu is a guess that is too short on a loaded server.

**4. Waits are longer in production.** `ERP_NAVIGATION_TIMEOUT_MS` and
`ERP_DOWNLOAD_TIMEOUT_MS` override `settings.json`; `render.yaml` sets both to
120000, because reaching iERP over the internet is slower than from the office.

### Comparing two machines

`GET /api/environment` reports what the box is running - Python, Playwright,
google-genai, the ERP URL, the timeouts and the browser settings - and the same
line is logged at startup. When something behaves differently, compare the two
reports first.

`GET /api/health` deliberately reports almost nothing. Render replaces an
instance whose health check does not answer within five seconds, so that
endpoint reads variables already in memory: no config file, no package
metadata, no disk, and no handing the request to a worker thread that a busy
run could leave it queued behind. A health check that does real work reports
the host's load rather than the app's health, and takes the service down with
it.

## Running on a small instance

Render's free plan is 512 MB of RAM and a shared tenth of a CPU, and that tenth
has to run headless Chromium. Symptoms of being under-resourced all look like
different bugs but are one problem:

| What you see | What is happening |
| --- | --- |
| Email: "health check failed (timed out after 5 seconds)" | The instance was too busy to answer in time, so the host replaced it. |
| `404` on a run the UI was polling | Runs live in memory. The restart ended the run and forgot its id. The message now says so. |
| `502` for a minute | The replacement instance is starting. |
| Logging in takes minutes | A tenth of a core driving a browser over the internet. |

### What it actually costs, measured

A 15-voucher run was profiled on 09-Dec-2026, sampling the Python process and
every Chromium child once a second:

| | |
| --- | --- |
| Python process at rest, before a run | 128 MB |
| Peak during the run, AI reading on | **725 MB** |
| Peak during the run, AI reading off | **644 MB** |
| Growth per voucher | 10-12 MB |

The free instance has 512 MB. That is the whole explanation for a 93-voucher
run dying at voucher 17: the browser had grown past what the host allows. AI
reading is not the main cost - Chromium is.

What the code does about it:

- **The browser is reopened every `ERP_RESTART_BROWSER_EVERY` vouchers** (10 on
  Render, 0 - never - on a laptop). Closing Chromium gives back everything it
  had accumulated. Each batch pays one more iERP login; the voucher numbering,
  the queue and the checker thread carry straight on across the restart.
- **pandas is no longer imported by a live run.** It costs ~50 MB resident and
  is only needed to read an offline Excel export, which a live run never does.
  That took the process at rest from 128 MB to 97 MB.
- Chromium launches with its unused subsystems off and one renderer
  (`LAUNCH_ARGS` in `erp/erp_client.py`), fonts and video are not fetched, and
  `GEMINI_MAX_CONCURRENCY` is 2 so fewer documents are held at once.

- **The run stops itself before the host kills it.** `MEMORY_STOP_PERCENT`
  (85 on Render) is checked between vouchers against the container's own
  cgroup reading - the number the host actually enforces, Chromium included.
  At that point the run finishes the checks it has queued, writes the report
  for the vouchers it did reach, and says where it got to, instead of
  disappearing. Run the same dates again to carry on. Outside a container
  there is no limit to read and the guard turns itself off, so a laptop is
  unaffected.

**It is not the employee dropdown.** That was the obvious suspect - the
trouble appeared around the same release - so the pre-dropdown commit
(`06b113f`) was checked out and profiled on the same 15 vouchers: it peaked at
**756 MB**, *higher* than today's 644 MB, because it had none of the trimming
above. The dropdown is not what made runs fail; a bigger date range is the
likelier difference.

**On paying to fix it:** Render's Starter plan is also 512 MB. It buys CPU, so
runs get faster, but it does **not** raise the memory ceiling. With the memory
guard a free instance now produces a usable report every time instead of
crashing - it just takes several runs to get through a long date range. The
plan that removes the limit altogether is one with 2 GB.

Images **are** still fetched, and must be. iERP's attach-document control is an
`<img>`; an image whose request was aborted collapses to zero size, Playwright
stops seeing it as visible, and no supporting document can be downloaded. A
live run failed exactly that way while this was being tuned.

None of that buys a core. If the service keeps being restarted mid-run, the
answer is a paid instance, not more tuning.

### The employee list on a host with no disk

On a laptop the list sits in `employees.json` and the picker is simply full
when the page opens. The free plan has no persistent disk, so that file is gone
after every restart - which, with a service that sleeps after 15 idle minutes,
is most mornings. Two things close the gap:

- **The browser keeps its own copy** (`localStorage`), so after the first load
  the picker is full the instant the page opens, restart or not. It holds names
  and ERP codes that every iERP user can already see, and it never leaves that
  browser. A server with an empty cache no longer blanks a picker that is
  already populated.
- **The server starts the read itself** when it finds its cache empty, so
  nobody has to find a button. That happens once per process: whoever has the
  run screen open polls that endpoint, and retrying on every poll would turn an
  iERP outage into a login attempt a second. After a failure, the read waits to
  be asked for.

### Why the progress log interleaves

Downloading and checking run side by side, so `Download 5` can appear before
`Check 3`. Both streams are labelled and the run says so when it starts.
Nothing is skipped and vouchers are still *checked* in order - duplicate
detection depends on that.

### If a run still fails on iERP

The error names the page the browser was actually on, and a DOM dump is written
to `logs/`. On the free Render plan those logs vanish on restart, so read them
from the dashboard while the service is up.

Note: if a Render build ever fails with `manifest unknown` for the Python base
image, that patch release has been withdrawn - change the `FROM python:` line
in the `Dockerfile` to the current patch of 3.13.

## Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| UI shows "Is the backend running?" | Start Uvicorn in the other terminal. |
| 400 "ERP_USERNAME / ERP_PASSWORD not set" | Fill in `.env`, or tick *Log in manually*. |
| 409 "run already in progress" | Wait for the current run; only one iERP session at a time. |
| Report saved with a timestamp suffix | The target `.xlsx` was open in Excel. Close it and re-run. |
| Extraction columns empty, readability "Not Available" | Gemini is off. Set `ENABLE_GEMINI_API=true` once authorized. |
| Login timeouts | iERP is slow under load — raise `navigation_timeout_ms` in `settings.json`. |
