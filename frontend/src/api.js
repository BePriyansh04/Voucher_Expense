// In production the UI is served by the backend itself, so API calls go to the
// same address. `npm run dev` talks to the local backend on port 8000.
const BASE_URL =
  import.meta.env.VITE_API_BASE ?? (import.meta.env.DEV ? "http://127.0.0.1:8000" : "");

const TOKEN_KEY = "voucher_agent_token";
const USER_KEY = "voucher_agent_user";

let onUnauthorized = () => {};

export const session = {
  token: () => localStorage.getItem(TOKEN_KEY) || "",
  user: () => {
    try {
      return JSON.parse(localStorage.getItem(USER_KEY) || "null");
    } catch {
      return null;
    }
  },
  save: (token, user) => {
    localStorage.setItem(TOKEN_KEY, token);
    localStorage.setItem(USER_KEY, JSON.stringify(user));
  },
  clear: () => {
    localStorage.removeItem(TOKEN_KEY);
    localStorage.removeItem(USER_KEY);
  },
  /** Called whenever the server says the sign-in is missing or expired. */
  onUnauthorized: (fn) => {
    onUnauthorized = fn;
  },
};

async function errorFrom(res, fallback) {
  let detail = `${fallback} (${res.status})`;
  try {
    const body = await res.json();
    if (body?.detail) detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
  } catch {
    // Non-JSON error body; keep the status-based message.
  }
  const err = new Error(detail);
  err.status = res.status;
  return err;
}

async function raw(path, options = {}) {
  const token = session.token();
  const res = await fetch(`${BASE_URL}${path}`, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...(options.headers || {}),
    },
  });
  if (res.status === 401 && !path.startsWith("/api/auth/login")) {
    session.clear();
    onUnauthorized();
  }
  return res;
}

async function request(path, options = {}) {
  const res = await raw(path, options);
  if (!res.ok) throw await errorFrom(res, "Request failed");
  return res.json();
}

async function download(path, filename) {
  const res = await raw(path);
  if (!res.ok) throw await errorFrom(res, "Download failed");
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

export const api = {
  login: async (username, password) => {
    const res = await raw("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ username, password }),
    });
    if (!res.ok) throw await errorFrom(res, "Sign-in failed");
    const data = await res.json();
    session.save(data.access_token, { username: data.username, name: data.name });
    return data;
  },

  health: () => request("/api/health"),

  config: () => request("/api/config"),

  startRun: (payload) => request("/api/run", { method: "POST", body: JSON.stringify(payload) }),

  getRun: (runId) => request(`/api/run/${runId}`),

  listRuns: () => request("/api/runs"),

  checkGemini: () => request("/api/gemini/check"),

  /** iERP's Name list for the employee picker (served from the cache). */
  employees: () => request("/api/employees"),

  /** Queue a re-read of iERP's Name list; poll employees() for the result. */
  stopRun: (runId) => request(`/api/run/${runId}/stop`, { method: "POST" }),
  refreshEmployees: () => request("/api/employees/refresh", { method: "POST" }),
  restoreEmployees: (employees) =>
    request("/api/employees/restore", {
      method: "POST",
      body: JSON.stringify({ employees: employees.map((e) => ({ value: e.value || "", label: e.label })) }),
    }),

  /** Report for one run: only the vouchers in that run's date range. */
  downloadRunReport: (runId, voucherKind = "cash") =>
    download(
      `/api/run/${runId}/report`,
      voucherKind === "tour"
        ? "Tour_Expense_Verification_Report.xlsx"
        : "Voucher_Verification_Report.xlsx"
    ),

  /** Every voucher checked so far for the selected voucher kind (cash or tour). */
  downloadAllReport: (voucherKind = "cash") =>
    download(
      `/api/report/download?scope=all&voucher_kind=${encodeURIComponent(voucherKind)}`,
      voucherKind === "tour"
        ? "Tour_Expense_Verification_All.xlsx"
        : "Voucher_Verification_All.xlsx"
    ),
};
