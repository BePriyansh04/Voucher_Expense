# Free-Tier MVP Architecture & Deployment Plan (Demo / Testing Phase)

**Objective:** Deliver a zero-cost, demonstrable **Accounts Department MVP** of the Desire Energy AI Expense Voucher Verification Agent using **only free tiers**, while keeping the codebase cleanly architected to migrate to paid production hosting without rewriting.

> **Strict Confidentiality & Cost Rules:**
> - **$0 spend:** No paid hosting, paid add-ons, or billing-dependent upgrades at this stage.
> - **Synthetic/Anonymized Data Only:** Never upload real Desire Energy employee documents or confidential financial data to free public hosting or the Gemini API free tier.

---

## 1. External Services Cost & Free-Tier Audit

| Component | Service / Option | Free without Payment? | Key Free-Tier Limits & Caveats |
|---|---|---|---|
| **Frontend Hosting** | **Vercel (Hobby)** *or* **Cloudflare Pages (Free)** | **Yes ($0)** | **Vercel Hobby** is strictly **non-commercial/personal use** per Vercel ToS (100 GB bandwidth/mo). For company-internal demos without ToS ambiguity, **Cloudflare Pages Free** permits commercial/internal static sites. Both host React + Vite SPAs cleanly. |
| **Backend API Hosting** | **Render Free Web Service** | **Yes ($0)** | **512 MB RAM**, ~0.1 shared CPU, **750 hrs/mo**, **spins down after 15 min idle** (~1 min cold start), **ephemeral filesystem** (wipes local files & SQLite on restart/redeploy). |
| **Database** | **SQLite (Demo Auto-Seed)** *or* **Neon Free PostgreSQL** | **Yes ($0)** | **Render Free Postgres expires in 30 days** (avoid). **SQLite** is simplest for a single-user MVP (auto-reseeded with synthetic demo vouchers on boot if wiped). **Neon Free Postgres** is permanently free (1 GB storage, 100 CU-hrs/mo, scales to zero after 5 min) when persistence across Render sleeps is desired. |
| **AI Extraction** | **Google Gemini API (AI Studio Free Tier)** | **Yes ($0, no card)** | Covers Flash-class models with per-project **RPM / TPM / RPD** quotas (`429` on excess). **Critical Data-Use Term:** Free-tier inputs/files may be used by Google to improve models (outside EEA/UK/CH)—use **only synthetic/anonymized data** in MVP. |
| **ERP Automation (Live)** | **Local Windows PC** (`ERP_MODE=live`) | **Yes ($0)** | **Cannot run reliably on Render Free** (512 MB RAM is too small for Playwright + Chromium, plus Desire iERP public internet reachability is unverified). Keep live Playwright scraping on a **local Windows machine** during MVP. |

---

## 2. Revised Architecture (Modular & Migration-Ready)

```text
┌──────────────────────────────────────────────────────────┐
│  React + Vite Accounts UI (Vercel Hobby / Cloudflare)    │
│  • Prominent [DEMO / TEST MODE] Banner                   │
│  • Demo Voucher Queue (APPROVE / DISAPPROVE / SUSPECT)   │
│  • Upload Synthetic Bill/UPI -> Test Gemini & Rules      │
│  • Inline Evidence Viewer + Manual Review Sign-Off       │
│  • Download Consolidated Voucher_Verification_Report.xlsx│
└───────────────────────────┬──────────────────────────────┘
                            │ HTTPS + Auth Token (CORS)
                            ▼
┌──────────────────────────────────────────────────────────┐
│  FastAPI Backend (Render Free Web Service - 512 MB)      │
│  • ERP_MODE=demo (Playwright disabled on free cloud)     │
│  • Lightweight Python: FastAPI + OpenPyXL + PyMuPDF      │
│    + google-genai + Desire Policy Engine                 │
│  • DB Abstraction (SQLAlchemy): SQLite OR Neon Postgres  │
│  • Configurable STORAGE_DIR (/tmp/demo_data on Render)   │
│  • Auto-seeds labeled [DEMO] vouchers if DB is empty     │
└──────────────────────────────────────────────────────────┘
```

### Features That Cannot Run on Free Cloud & Free Testing Alternatives

| Feature | Why It Cannot Run Reliably on Free Cloud | Free Testing Alternative |
|---|---|---|
| **Live Desire iERP Scraping (Playwright)** | Chromium + Python exceeds Render Free's **512 MB RAM** limit; long multi-voucher scrapes hit request/CPU limits; iERP network reachability from cloud is unverified. | Test live ERP extraction **locally on Windows** (`python scripts/phase2_single_voucher_poc.py` / `python main.py`), and use **Demo/Test Mode** + manual synthetic file upload on the hosted web demo. |
| **Permanent Bill/Attachment Storage** | Render Free filesystem is **ephemeral** (wiped on sleep/redeploy). | Store demo/uploaded attachments in configurable `STORAGE_DIR` (re-seeded with sample files on boot); switch `STORAGE_DIR` to a Persistent Disk or S3/R2 bucket in paid production. |
| **Unattended Background Worker** | Render Free web services sleep after 15 min inactivity, terminating background threads. | Keep Demo extraction/upload checks **synchronous or short-lived per voucher** (1 voucher at a time); add a dedicated worker (Celery/RQ/Render Background Worker) in paid production. |

---

## 3. Demo / Test Mode Capabilities

When `ERP_MODE=demo` (default on free hosting):
1. **Clear Synthetic Labeling:** All preloaded records carry `[DEMO]` voucher IDs/names and a persistent UI warning banner (`"DEMO / TEST MODE — Synthetic Data Only. Do not upload real company or employee financial documents."`).
2. **Preloaded Realistic Scenarios:** Seeds sample vouchers covering Desire Energy's key policy outcomes:
   - Clear bill + UPI -> **`APPROVE`**
   - Proper sealed invoice ≤ ₹5,000 without UPI -> **`APPROVE`**
   - Cash payment > ₹2,000 / amount mismatch / wrong subgroup -> **`DISAPPROVE`**
   - Unclear transaction reference / unreadable scan / potential duplicate -> **`SUSPECT`**
3. **Interactive Test Upload Flow:** Accounts team can upload a synthetic PDF/JPG/PNG bill or UPI screenshot against a test voucher, run live Gemini extraction (within free-tier limits, or offline mock fallback if `ENABLE_GEMINI_API=false`), run Desire Energy's deterministic policy validator, record a manual reviewer decision/remarks, and download `Voucher_Verification_Report.xlsx`.
4. **Live ERP Configurability:** Setting `ERP_MODE=live` enables Playwright endpoints when running locally on Windows or on future paid infrastructure.

---

## 4. Clean Migration Path to Paid Production

| Concern | Free MVP Setting | Paid Production Setting (Zero Code Rewrite) |
|---|---|---|
| **Database** | `DATABASE_URL=sqlite:///./database/voucher_agent.db` (or Neon Free Postgres) | `DATABASE_URL=postgresql+psycopg://...` (Managed PostgreSQL) |
| **Storage** | `STORAGE_DIR=/tmp/voucher_storage` (Render ephemeral) | `STORAGE_DIR=/data` (Render Persistent Disk / Azure Files / S3) |
| **ERP Integration** | `ERP_MODE=demo` on Render; `ERP_MODE=live` on local Windows | `ERP_MODE=live` on Docker VM / Render Standard+ (2 GB+ RAM) with static outbound IP |
| **AI Privacy** | Gemini Free Tier (`synthetic data only`) | Gemini Paid Tier / Vertex AI (no training on inputs) |
| **Background Jobs** | Single-voucher in-process execution | Dedicated background worker / Redis queue |

---

## 5. Proposed Implementation Steps (Once Approved)

1. **Database Abstraction (`database/repository.py`):** Introduce SQLAlchemy layer supporting both SQLite and PostgreSQL via `DATABASE_URL`, preserving existing CLI compatibility.
2. **Demo Seed & Synthetic Fixtures (`modules/demo_seed.py`):** Create anonymized `[DEMO]` vouchers and sample synthetic PDF/PNG bill images for instant demonstration.
3. **FastAPI Backend (`api/server.py`, `api/auth.py`):** Endpoints for login auth, demo/upload verification, voucher queue, attachment preview, human review saving, and Excel download; lightweight `requirements-api.txt` (excluding Playwright) for Render Free 512 MB RAM.
4. **React + Vite Accounts UI (`frontend/`):** Clean verification workbench with `[DEMO / TEST MODE]` banner, queue filters, inline PDF/image preview, 8-check breakdown, manual review form, upload-to-test modal, and Excel report download.
5. **Free Deployment Configs:** `render.yaml` (Free Web Service, `ERP_MODE=demo`), `frontend/vercel.json` (plus Cloudflare Pages instructions), and step-by-step free setup guide.
