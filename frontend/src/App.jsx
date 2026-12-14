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
  Square,
  Users,
  XCircle,
} from "lucide-react";
import { api, session } from "./api";
import Login from "./Login";

const ACTIVE = new Set(["queued", "running"]);

const KINDS = {
  cash: { title: "Cash Payment", sub: "Expense Master / Reimbursement Policy", policy: "Reimbursement Policy" },
  tour: { title: "Tour Expense", sub: "TA/DA Policy: lodging, DA, travel, km", policy: "TA/DA Policy" },
};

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
const EMPLOYEE_STORE_KEY = "voucher.employees.v1";

/** This browser's copy of the employee list. Never throws: a browser with
 *  storage disabled, or a half-written entry, simply means no copy. */
function readStoredEmployees() {
  try {
    const raw = window.localStorage.getItem(EMPLOYEE_STORE_KEY);
    if (!raw) return { employees: [], fetched_at: "" };
    const data = JSON.parse(raw);
    if (!Array.isArray(data?.employees)) return { employees: [], fetched_at: "" };
    return { employees: data.employees, fetched_at: data.fetched_at || "" };
  } catch {
    return { employees: [], fetched_at: "" };
  }
}

function writeStoredEmployees(employees, fetched_at) {
  try {
    if (!employees?.length) return;
    window.localStorage.setItem(EMPLOYEE_STORE_KEY, JSON.stringify({ employees, fetched_at }));
  } catch {
    // Storage full or blocked. The picker still works; it just reloads next time.
  }
}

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
  const [voucherKind, setVoucherKind] = useState("cash");
  const [employee, setEmployee] = useState("");
  // Seeded from this browser's own copy. The server keeps its cache on disk,
  // and the free hosting plan has no disk: every restart empties it and the
  // picker would be blank again until a fresh iERP read finished. The list is
  // names and ERP codes that every iERP user can already see, and it stays in
  // this browser, so keeping a copy here costs nothing and makes the picker
  // instant - the way it behaves on a laptop, where the file survives.
  const [employees, setEmployees] = useState(() => readStoredEmployees().employees);
  const [employeeMeta, setEmployeeMeta] = useState(() => ({
    count: readStoredEmployees().employees.length,
    fetched_at: readStoredEmployees().fetched_at,
    refresh: {},
  }));
  const [employeeSearch, setEmployeeSearch] = useState("");
  const [loadingEmployees, setLoadingEmployees] = useState(false);

  const [run, setRun] = useState(null);
  const [starting, setStarting] = useState(false);
  const [stopRequested, setStopRequested] = useState(false);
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

    loadEmployees();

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
            error: config?.persistent_storage
              ? "The verification service restarted, so this run was stopped. Vouchers already checked are saved - start a new run and it carries on from where this one got to."
              : "The verification service restarted, so this run was stopped. This server keeps nothing across a restart, so a new run starts from the beginning. Use a smaller date range, or give it a database that survives.",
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
  const stopping = Boolean(run?.stopping) || stopRequested;

  async function handleStop() {
    if (!run?.run_id) return;
    setErrMsg("");
    setStopRequested(true);
    try {
      await api.stopRun(run.run_id);
      setRun(await api.getRun(run.run_id));
    } catch (err) {
      setErrMsg(err.message);
      setStopRequested(false);
    }
  }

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
        voucher_kind: voucherKind,
        employee: employee.trim() || null,
      });
      setStopRequested(false);
      localStorage.setItem(RUN_KEY, started.run_id);
      const snapshot = await api.getRun(started.run_id);
      setRun(snapshot);
    } catch (err) {
      setErrMsg(err.message);
    } finally {
      setStarting(false);
    }
  }

  async function loadEmployees() {
    try {
      const data = await api.employees();

      // A host with no disk loses its copy on every restart. Reading it back
      // from iERP costs a full login, and holds the one ERP worker for minutes
      // - so a run started just afterwards waits behind it. When this browser
      // still has the list, hand it back instead: instant, and no iERP trip.
      const stored = readStoredEmployees();
      if (!data.count && stored.employees.length) {
        try {
          const restored = await api.restoreEmployees(stored.employees);
          setEmployees(stored.employees);
          setEmployeeMeta({ count: restored.count, fetched_at: restored.fetched_at, refresh: {} });
          return { ...data, count: restored.count, employees: stored.employees };
        } catch {
          // Fall through: showing this browser's copy still beats nothing.
        }
      }

      applyEmployees(data);
      // Follow a read that is already going, rather than offering a button for
      // work in progress.
      const state = data?.refresh?.status;
      if (!data.count && (state === "queued" || state === "running") && !loadingEmployees) {
        watchEmployeeRefresh();
      }
      return data;
    } catch (err) {
      if (err.status !== 401) setErrMsg(err.message);
      return null;
    }
  }

  /** Take the server's answer, but keep this browser's list when the server
   *  has none: a restart empties its cache, and showing a blank picker when we
   *  already have the names would be a step backwards. */
  function applyEmployees(data) {
    const fromServer = data.employees || [];
    if (fromServer.length) {
      setEmployees(fromServer);
      setEmployeeMeta({ count: data.count, fetched_at: data.fetched_at, refresh: data.refresh || {} });
      writeStoredEmployees(fromServer, data.fetched_at);
      return;
    }
    const stored = readStoredEmployees();
    setEmployees(stored.employees);
    setEmployeeMeta({
      count: stored.employees.length,
      fetched_at: stored.fetched_at,
      refresh: data.refresh || {},
    });
  }

  /** Poll until the queued iERP read finishes. It runs on the same single
   *  worker as the verification runs, so it may wait for one to finish. */
  async function watchEmployeeRefresh() {
    setLoadingEmployees(true);
    try {
      for (let i = 0; i < 240; i++) {
        await new Promise((r) => setTimeout(r, 1000));
        const data = await api.employees().catch(() => null);
        if (!data) continue;
        applyEmployees(data);
        const state = data?.refresh?.status;
        if (state === "completed") break;
        if (state === "failed") {
          setErrMsg(data.refresh.error || "Could not read the employee list from iERP.");
          break;
        }
      }
    } finally {
      setLoadingEmployees(false);
    }
  }

  /** Ask iERP for the Name list now. */
  async function handleRefreshEmployees() {
    setErrMsg("");
    try {
      await api.refreshEmployees();
      await watchEmployeeRefresh();
    } catch (err) {
      setErrMsg(err.message);
      setLoadingEmployees(false);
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
      if (scope === "run") await api.downloadRunReport(run.run_id, run.voucher_kind || voucherKind);
      else await api.downloadAllReport(voucherKind);
    } catch (err) {
      setErrMsg(err.message);
    }
  }

  const allHistoryAvailable =
    voucherKind === "tour"
      ? Boolean(config?.tour_report_available || (run?.status === "completed" && run?.voucher_kind === "tour"))
      : Boolean(config?.report_available || (run?.status === "completed" && run?.voucher_kind !== "tour"));
  const lastReportModified =
    voucherKind === "tour" ? config?.tour_report_modified : config?.report_modified;

  // The picker lists everyone; the search box only narrows what is rendered.
  // The chosen person always stays in the list, so narrowing cannot silently
  // drop the current selection.
  const employeeQuery = employeeSearch.trim().toLowerCase();
  const visibleEmployees = employeeQuery
    ? employees.filter((e) => e.label.toLowerCase().includes(employeeQuery) || e.filter === employee)
    : employees;
  const chosenEmployee = employees.find((e) => e.filter === employee);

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
          <div className="kind-toggle" role="radiogroup" aria-label="Voucher type">
            {Object.entries(KINDS).map(([key, k]) => (
              <label key={key} className={`kind-option ${voucherKind === key ? "active" : ""}`}>
                <input
                  type="radio"
                  name="voucher-kind"
                  value={key}
                  checked={voucherKind === key}
                  disabled={isRunning}
                  onChange={() => setVoucherKind(key)}
                />
                <span className="kind-title">{k.title}</span>
                <span className="kind-sub">{k.sub}</span>
              </label>
            ))}
          </div>

          <p className="panel-hint">
            Pick the {voucherKind === "tour" ? "tour" : "voucher"} date range. The agent logs in to Desire iERP,
            downloads each {KINDS[voucherKind].title.toLowerCase()} voucher and its supporting documents,
            checks them against the {KINDS[voucherKind].policy}, and writes an Excel report with an
            Approve / Disapprove / Suspect call per line item.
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

            <label className="field employee-field">
              <span>
                Employee{" "}
                <HelpCircle
                  size={13}
                  title="iERP's own Name list. People who share a name are told apart by the ERP code after it."
                />
              </span>

              {employees.length > 0 ? (
                <>
                  <input
                    type="search"
                    className="employee-search"
                    placeholder={`Type to narrow ${employees.length} employees...`}
                    value={employeeSearch}
                    disabled={isRunning}
                    onChange={(e) => setEmployeeSearch(e.target.value)}
                  />
                  <select
                    className="employee-select"
                    value={employee}
                    disabled={isRunning}
                    onChange={(e) => setEmployee(e.target.value)}
                  >
                    <option value="">All employees</option>
                    {visibleEmployees.map((e) => (
                      <option key={`${e.value}|${e.label}`} value={e.filter}>
                        {e.label}
                      </option>
                    ))}
                  </select>
                  <span className="employee-note">
                    {employeeQuery && visibleEmployees.length === 0
                      ? "No employee matches that."
                      : employee
                        ? `Checking only ${chosenEmployee ? chosenEmployee.label : employee}.`
                        : "All employees."}{" "}
                    <button
                      type="button"
                      className="link-button"
                      onClick={handleRefreshEmployees}
                      disabled={loadingEmployees || isRunning}
                      title="Re-read the Name list from iERP. Runs after any verification in progress."
                    >
                      {loadingEmployees ? "Updating..." : "Update list"}
                    </button>
                  </span>
                </>
              ) : (
                <>
                  <button
                    type="button"
                    className="btn-secondary employee-load"
                    onClick={handleRefreshEmployees}
                    disabled={loadingEmployees || isRunning}
                  >
                    {loadingEmployees ? <Loader2 size={14} className="spin" /> : <Users size={14} />}
                    {loadingEmployees ? " Reading from iERP..." : " Load employee list"}
                  </button>
                  <span className="employee-note">
                    {loadingEmployees
                      ? "Signing in to iERP to read the Name list. On a small server this takes a few minutes, and no verification can run until it finishes."
                      : "Nobody has this list yet, so reading it needs one iERP login. After that your browser keeps a copy and the picker is instant. Any verification run also fills it in."}
                  </span>
                </>
              )}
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
                  {stopping
                    ? "Stopping..."
                    : run?.status === "queued"
                      ? "Queued..."
                      : starting
                        ? "Starting..."
                        : "Running..."}
                </>
              ) : (
                <>
                  <Play size={16} /> Run verification
                </>
              )}
            </button>

            {isRunning ? (
              <button
                className="btn-secondary btn-stop"
                onClick={handleStop}
                disabled={stopping}
                title={
                  run?.status === "queued"
                    ? "This run has not started; stopping drops it from the queue"
                    : "Stops after the voucher now in progress, and discards what this run checked"
                }
              >
                <Square size={16} /> {stopping ? "Stopping..." : "Stop"}
              </button>
            ) : null}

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
              disabled={!allHistoryAvailable}
              title={`Every ${KINDS[voucherKind].title.toLowerCase()} voucher checked so far, across all runs and users`}
            >
              <FileSpreadsheet size={16} />{" "}
              {voucherKind === "tour" ? "Full tour history" : "Full cash history"}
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

            {lastReportModified && !run && (
              <span className="muted">
                Last {KINDS[voucherKind].title.toLowerCase()} report generated{" "}
                {lastReportModified.replace("T", " ")}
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
              {run.status === "cancelled" && <Square size={18} className="fail-icon" />}
              {KINDS[run.voucher_kind || "cash"].title} run {run.run_id} — {run.from_date} to {run.till_date}
              {run.employee ? ` — employee ${run.employee}` : ""}
            </h2>

            {run.status === "running" && run.stopping && (
              <div className="warn-box">
                <Square size={16} />
                <span>
                  Stopping. The voucher now in progress has to finish first - a browser step
                  cannot be cut off halfway - and then this run's checked lines are discarded,
                  so running again starts from the first voucher.
                </span>
              </div>
            )}

            {run.status === "queued" && (
              <div className="queue-box">
                <Users size={16} />
                <span>
                  Waiting in the queue: <strong>position {run.queue_position}</strong>
                  {run.runs_ahead > 0 && ` (${run.runs_ahead} job${run.runs_ahead > 1 ? "s" : ""} ahead of yours)`}.
                  {/* Whatever is holding the one ERP login, not only another
                      person's run. Saying "queued" with nothing named here is
                      what made the server look stuck. */}
                  {run.running_now ? (
                    <> Now running: {run.running_now.what}.</>
                  ) : (
                    <> Nothing else is running; yours starts in a moment.</>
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

            {run.notice && (
              <div className="warn-box">
                <AlertCircle size={16} /> <span>{run.notice}</span>
              </div>
            )}

            {run.status === "completed" && !run.notice && (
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
