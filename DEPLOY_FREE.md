# Free deployment: GitHub + Render (API) + Vercel (web page)

```
 browser ──> Vercel (free)            ──API calls──> Render free web service
             the web page (React)                     FastAPI + run queue + headless Chrome
                                                      ──> Desire iERP,  ──> Gemini (free key)
```

## What "free" costs you - read first

| Limit | Effect | What to do |
|---|---|---|
| Render free **sleeps after 15 idle minutes** | First sign-in after a quiet spell waits ~1 min (the page says "waking up") | Normal. An open run page keeps it awake during a run |
| Render free has **no disk** | Database, reports, downloaded bills are **wiped** on every sleep, restart or redeploy | **Download the report as soon as the run finishes.** Every run re-checks vouchers from scratch |
| One **shared sign-in** (`Voucher`) for everyone | Anyone who learns the password can open the site and the bills; runs all show "Voucher" | Share it only with the team; change it (step 2) when someone leaves |
| Render free has **512 MB RAM** | Chrome + the app is tight; very large runs may crash ("out of memory" in Render logs) | Run a few days at a time; Gemini reads limited to 3 at once |
| Gemini **free key** | ~20 reads per model per day on some models; Google may use the data to improve its products | Fine for trials. Use a billing-enabled key before real use |
| iERP must be reachable from the internet | Render's servers are not in your office | Test: open https://ierp.desireenergy.in on a phone with Wi-Fi off |

Upgrade path: Render paid plan + disk -> see `DEPLOY_RENDER.md`.

---

## 1. Push the code to GitHub

1. Create an **empty, private** repository on github.com (no README), e.g. `voucher-verification`.
2. Install Git for Windows, then in PowerShell:

```powershell
cd "C:\Users\Priyansh Burman\Downloads\AI_Expense_Voucher_Agent\SourceCode"
git init
git add .
git status          # must NOT list .env, users.json, database/*.db, output/, downloaded_data/
git commit -m "Voucher verification app"
git branch -M main
git remote add origin https://github.com/<you>/voucher-verification.git
git push -u origin main
```

## 2. Sign-in

Nothing to set up: everyone signs in with the shared team account
**`Voucher`** and the team password agreed in chat. Only a salted hash of the
password is in the code, never the password itself.

To **change the password** (e.g. someone leaves): Render -> the service ->
**Environment** -> add `APP_DEFAULT_PASSWORD` = the new password -> Save
(it redeploys). Locally, put the same line in `.env`.

Optional, later: separate accounts per person still work
(`python manage_users.py add ...` then `export` -> Render env var `APP_USERS_JSON`).

## 3. Backend on Render (free)

1. render.com -> **New** -> **Blueprint** -> connect GitHub -> pick the repo.
   Render reads `render.yaml` (plan: free, region: Singapore).
2. Fill in when asked:
   - `ERP_USERNAME`, `ERP_PASSWORD` - the iERP login the bot uses
   - `GEMINI_API_KEY`
   - `CORS_ORIGINS` - leave as `https://example.com` for now; set in step 5
3. **Apply**. First build ~5-10 min. When **Live**, open
   `https://voucher-verification-api.onrender.com/api/health` -> `{"status":"ok",...}`.
   Copy this base URL (without `/api/health`).

## 4. Web page on Vercel (free)

1. vercel.com -> **Add New** -> **Project** -> import the same GitHub repo.
2. **Root Directory**: `frontend` (Vercel then detects Vite; `frontend/vercel.json` sets the rest).
3. **Environment Variables**: `VITE_API_BASE` = the Render URL from step 3,
   e.g. `https://voucher-verification-api.onrender.com` (no trailing slash).
4. **Deploy**. Copy the Vercel address, e.g. `https://voucher-verification.vercel.app`.

## 5. Connect them

Render -> the service -> **Environment** -> `CORS_ORIGINS` = the Vercel address
from step 4 (several allowed, comma-separated) -> **Save** (it redeploys).

Without this the browser blocks the page from calling the API ("Failed to fetch").

## 6. First check

1. Open the Vercel address -> sign in as `Voucher` (first time may show "waking up").
2. **Test Gemini** -> Connected.
3. Run one day with **Max vouchers = 2**; watch the log; **download the report straight away**.

## Updating later

`git add . ; git commit -m "..." ; git push` -> Render and Vercel both redeploy
automatically. A Render redeploy stops a running check and clears its data.
