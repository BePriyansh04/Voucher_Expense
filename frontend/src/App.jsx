import React, { useEffect, useRef, useState } from "react";
import {
  AlertCircle,
  CalendarDays,
  CheckCircle2,
  Download,
  FileSpreadsheet,
  HelpCircle,
  Loader2,
  Play,
  LogOut,
  ShieldCheck,
  Sparkles,
  Users,
  XCircle,
} from "lucide-react";
import { api, session } from "./api";
import Login from "./Login";

const ACTIVE = new Set(["queued", "running"]);

const MONTHS = [
  "Jan", "Feb", "Mar", "Apr", "May", "Jun",
  "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
];

/** Browser date input gives yyyy-mm-dd; iERP expects dd-MMM-yyyy. */
function toErpDate(isoDate) {
  if (!isoDate) return "";
  const [y, m, d] = isoDate.split("-");
  return `${d}-${MONTHS[Number(m) - 1]}-${y}`;
}

/** Reverse of toErpDate, so defaults from the API can seed the date inputs. */
function toIsoDate(erpDate) {
  if (!erpDate) return "";
  const [d, mon, y] = erpDate.split("-");
  const monthIdx = MONTHS.indexOf(mon);
  if (monthIdx < 0) return "";
  return `${y}-${String(monthIdx + 1).padStart(2, "0")}-${d.padStart(2, "0")}`;
}

function todayIso() {
  return new Date().toISOString().slice(0, 10);
}

function daysAgoIso(days) {
  const d = new Date();
  d.setDate(d.getDate() - days);
  return d.toISOString().slice(0, 10);
}

function StatCard({ label, value, tone }) {
  return (
    <div className={`stat-card ${tone || ""}`}>
      <span className="stat-label">{label}</span>
      <strong className="stat-value">{value}</strong>
    </div>
  );
}

const RUN_KEY = "voucher_agent_run";

/** Signed out -> sign-in page; signed in -> run screen. */
export default function App() {
  const [user, setUser] = useState(() => (session.token() ? session.user() : null));
  const [notice, setNotice] = useState("");

  useEffect(() => {
    session.onUnauthorized(() => {
      setUser(null);
      setNotice("Your session has expired. Please sign in again.");
    });
  }, []);

  if (!user) {
    return (
      <Login
        notice={notice}
        onSignedIn={(u) => {
          setNotice("");
          setUser(u);
        }}
      />
    );
  }
  return (
    <RunScreen
      user={user}
      onSignOut={() => {
        session.clear();
        localStorage.removeItem(RUN_KEY);
        setUser(null);
      }}
    />
  );
}

function RunScreen({ user, onSignOut }) {
  const [config, setConfig] = useState(null);
  const [configError, setConfigError] = useState("");

  const [fromDate, setFromDate] = useState(daysAgoIso(7));
  const [tillDate, setTillDate] = useState(todayIso());
  const [maxVouchers, setMaxVouchers] = useState("");
  const [forceReprocess, setForceReprocess] = useState(false);
  const [manualLogin, setManualLogin] = useState(false);

  const [run, setRun] = useState(null);
  const [starting, setStarting] = useState(false);
  const [errMsg, setErrMsg] = useState("");
  const [geminiCheck, setGeminiCheck] = useState(null);
  const [checkingGemini, setCheckingGemini] = useState(false);

  const pollRef = useRef(null);
  const logEndRef = useRef(null);

  // Load server configuration once on mount.
  useEffect(() => {
    api
      .config()
      .then((c) => {
        setConfig(c);
        if (c.default_from_date) setFromDate(toIsoDate(c.default_from_date) || daysAgoIso(7));
        if (c.default_till_date) setTillDate(toIsoDate(c.default_till_date) || todayIso());
      })
      .catch((err) => {
        if (err.status !== 401) setConfigError(`${err.message}. Is the verification service running?`);
      });

    // After a page refresh, pick up the run this browser last started.
    const lastRunId = localStorage.getItem(RUN_KEY);
    if (lastRunId) {
      api
        .getRun(lastRunId)
        .then(setRun)
        .catch(() => localStorage.removeItem(RUN_KEY));
    }
  }, []);

  // Poll the run while it is waiting in the queue or running.
  useEffect(() => {
    if (!run?.run_id || !ACTIVE.has(run.status)) {
      if (pollRef.current) {
        clearInterval(pollRef.current);
        pollRef.current = null;
      }
      return undefined;
    }

    pollRef.current = setInterval(async () => {
      try {
        const snapshot = await api.getRun(run.run_id);
        setRun(snapshot);
      } catch (err) {
        if (err.status === 404) {
          // The server keeps runs in memory; a restart forgets them and stops the run.
          setRun((prev) => ({
            ...prev,
            status: "failed",
            error:
              "The verification service restarted, so this run was stopped. " +
              "Lines already checked are saved; start a new run to continue.",
          }));
        } else {
          setErrMsg(err.message);
        }
      }
    }, 1500);

    return () => clearInterval(pollRef.current);
  }, [run?.run_id, run?.status]);

  // Keep the newest progress line in view.
  useEffect(() => {
    logEndRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [run?.progress?.length]);

  const isRunning = ACTIVE.has(run?.status);

  async function handleRun() {
    setErrMsg("");
    setStarting(true);
    try {
      const started = await api.startRun({
        from_date: toErpDate(fromDate),
        till_date: toErpDate(tillDate),
        max_vouchers: maxVouchers ? Number(maxVouchers) : null,
        force_reprocess: forceReprocess,
        manual_login: manualLogin,
      });
      localStorage.setItem(RUN_KEY, started.run_id);
      const snapshot = await api.getRun(started.run_id);
      setRun(snapshot);
    } catch (err) {
      setErrMsg(err.message);
    } finally {
      setStarting(false);
    }
  }

  async function handleGeminiCheck() {
    setCheckingGemini(true);
    setGeminiCheck(null);
    try {
      setGeminiCheck(await api.checkGemini());
    } catch (err) {
      setGeminiCheck({ ok: false, model: config?.gemini_model || "", message: err.message });
    } finally {
      setCheckingGemini(false);
    }
  }

  async function handleDownload(scope = "run") {
    setErrMsg("");
    try {
      if (scope === "run") await api.downloadRunReport(run.run_id);
      else await api.downloadAllReport();
    } catch (err) {
      setErrMsg(err.message);
    }
  }

  const stats = run?.stats || {};
  const hasStats = Object.keys(stats).length > 0;

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="topbar-left">
          <ShieldCheck size={26} className="brand-icon" />
          <div>
            <h1>Desire Energy — Expense Voucher Verification</h1>
            <p>
              {config ? (
                <>
                  iERP: <strong>{config.erp_base_url}</strong>
                  {config.erp_username && (
                    <>
                      {" "}
                      | User: <strong>{config.erp_username}</strong>
                    </>
                  )}{" "}
                  | AI reading:{" "}
                  <strong>
                    {config.gemini_enabled
                      ? `Gemini ${config.gemini_model}${config.gemini_key_set ? "" : " (no API key)"}`
                      : "Off"}
                  </strong>
                </>
              ) : (
                "Connecting to the verification service..."
              )}
            </p>
          </div>
        </div>
        <div className="topbar-user">
          <span>
            Signed in as <strong>{user.name}</strong>
          </span>
          <button className="btn-signout" onClick={onSignOut}>
            <LogOut size={14} /> Sign out
          </button>
        </div>
      </header>

      <main className="main-content">
        {configError && (
          <div className="error-box">
            <AlertCircle size={16} /> {configError}
          </div>
        )}

        {config && !config.erp_credentials_set && (
          <div className="warn-box">
            <AlertCircle size={16} />
            <span>
              ERP_USERNAME / ERP_PASSWORD are not set in <code>.env</code>. Either set them, or
              tick &ldquo;Log in manually&rdquo; below to sign in yourself when the browser opens.
            </span>
          </div>
        )}

        {config && config.gemini_enabled && !config.gemini_key_set && (
          <div className="warn-box">
            <AlertCircle size={16} />
            <span>
              Gemini reading is on but <code>GEMINI_API_KEY</code> is empty in <code>.env</code>.
              Supportings will not be read and those lines will come out as Suspect.
            </span>
          </div>
        )}

        {config && !config.gemini_enabled && (
          <div className="warn-box">
            <AlertCircle size={16} />
            <span>
              AI document reading is off (<code>ENABLE_GEMINI_API=false</code>). Verdicts will rest
              on iERP metadata only.
            </span>
          </div>
        )}

        {/* ---------- Run panel ---------- */}
        <section className="panel run-panel">
          <h2>
            <CalendarDays size={18} /> Retrieve and verify vouchers
          </h2>
          <p className="panel-hint">
            Pick the voucher date range. The agent logs in to Desire iERP, downloads each
            voucher and its supporting documents, checks them against the Reimbursement Policy,
            and writes an Excel report with an Approve / Disapprove / Suspect call per line item.
          </p>

          <div className="field-row">
            <label className="field">
              <span>From date</span>
              <input
                type="date"
                value={fromDate}
                max={tillDate}
                disabled={isRunning}
                onChange={(e) => setFromDate(e.target.value)}
              />
            </label>

            <label className="field">
              <span>Till date</span>
              <input
                type="date"
                value={tillDate}
                min={fromDate}
                disabled={isRunning}
                onChange={(e) => setTillDate(e.target.value)}
              />
            </label>

            <label className="field narrow">
              <span>
                Max vouchers{" "}
                <HelpCircle size={13} title="Leave blank for all. Useful for a quick trial run." />
              </span>
              <input
                type="number"
                min="1"
                placeholder="All"
                value={maxVouchers}
                disabled={isRunning}
                onChange={(e) => setMaxVouchers(e.target.value)}
              />
            </label>
          </div>

          <div className="checkbox-row">
            <label>
              <input
                type="checkbox"
                checked={forceReprocess}
                disabled={isRunning}
                onChange={(e) => setForceReprocess(e.target.checked)}
              />
              Re-verify vouchers even if unchanged since the last run
            </label>
            <label>
              <input
                type="checkbox"
                checked={manualLogin}
                disabled={isRunning}
                onChange={(e) => setManualLogin(e.target.checked)}
              />
              Log in manually in the browser (for OTP / captcha)
            </label>
          </div>

          <div className="actions-row">
            <button className="btn-primary" onClick={handleRun} disabled={isRunning || starting}>
              {isRunning || starting ? (
                <>
                  <Loader2 size={16} className="spin" />{" "}
                  {run?.status === "queued" ? "Queued..." : starting ? "Starting..." : "Running..."}
                </>
              ) : (
                <>
                  <Play size={16} /> Run verification
                </>
              )}
            </button>

            <button
              className="btn-secondary"
              onClick={() => handleDownload("run")}
              disabled={!run?.report_available}
              title="Vouchers from your run's date range only"
            >
              <Download size={16} /> Download Excel report
            </button>

            <button
              className="btn-secondary"
              onClick={() => handleDownload("all")}
              disabled={!config?.report_available && run?.status !== "completed"}
              title="Every voucher checked so far, across all runs and users"
            >
              <FileSpreadsheet size={16} /> Full history
            </button>

            <button
              className="btn-secondary"
              onClick={handleGeminiCheck}
              disabled={checkingGemini || !config}
              title="Checks the API key and model. Sends no voucher data."
            >
              {checkingGemini ? <Loader2 size={16} className="spin" /> : <Sparkles size={16} />} Test
              Gemini
            </button>

            {config?.report_available && !run && (
              <span className="muted">
                Last report generated {config.report_modified.replace("T", " ")}
              </span>
            )}
          </div>

          {geminiCheck && (
            <div className={geminiCheck.ok ? "success-box" : "error-box"}>
              {geminiCheck.ok ? <CheckCircle2 size={16} /> : <AlertCircle size={16} />}
              <span>
                Gemini ({geminiCheck.model}): {geminiCheck.message}
              </span>
            </div>
          )}

          {errMsg && (
            <div className="error-box">
              <AlertCircle size={16} /> {errMsg}
            </div>
          )}
        </section>

        {/* ---------- Progress panel ---------- */}
        {run && (
          <section className="panel progress-panel">
            <h2>
              {ACTIVE.has(run.status) && <Loader2 size={18} className="spin" />}
              {run.status === "completed" && <CheckCircle2 size={18} className="ok-icon" />}
              {run.status === "failed" && <XCircle size={18} className="fail-icon" />}
              Run {run.run_id} — {run.from_date} to {run.till_date}
            </h2>

            {run.status === "queued" && (
              <div className="queue-box">
                <Users size={16} />
                <span>
                  Waiting in the queue: <strong>position {run.queue_position}</strong>
                  {run.runs_ahead > 0 && ` (${run.runs_ahead} run${run.runs_ahead > 1 ? "s" : ""} ahead of yours)`}.
                  {run.running_now && (
                    <>
                      {" "}
                      Now running: {run.running_now.started_by}&rsquo;s run for{" "}
                      {run.running_now.from_date} to {run.running_now.till_date}.
                    </>
                  )}{" "}
                  Your run starts automatically; you can leave this page open or come back later.
                </span>
              </div>
            )}

            {hasStats && (
              <div className="stat-grid">
                <StatCard label="Vouchers retrieved" value={stats.vouchers_retrieved ?? 0} />
                <StatCard label="Line items verified" value={(stats.new_items ?? 0) + (stats.updated_items ?? 0)} />
                <StatCard label="Supportings downloaded" value={stats.attachments_downloaded ?? 0} />
                <StatCard label="Supportings read by AI" value={stats.documents_ai_read ?? 0} />
                <StatCard label="Approve" value={stats.approve_count ?? 0} tone="green" />
                <StatCard label="Disapprove" value={stats.disapprove_count ?? 0} tone="red" />
                <StatCard label="Suspect" value={stats.suspect_count ?? 0} tone="amber" />
              </div>
            )}

            {run.status === "failed" && run.error && (
              <div className="error-box">
                <AlertCircle size={16} /> {run.error}
              </div>
            )}

            {run.status === "completed" && (
              <div className="success-box">
                <FileSpreadsheet size={16} />
                <span>
                  Verification finished. The Excel report includes a clickable{" "}
                  <strong>Supporting Documents Link</strong> on every row that opens that
                  voucher&rsquo;s supportings in iERP.
                </span>
              </div>
            )}

            <div className="log-box">
              {(run.progress || []).map((entry, idx) => (
                <div className="log-line" key={idx}>
                  <span className="log-time">{entry.time}</span>
                  <span className="log-msg">{entry.message}</span>
                </div>
              ))}
              <div ref={logEndRef} />
            </div>
          </section>
        )}
      </main>
    </div>
  );
}
