import React, { useState } from "react";
import { AlertCircle, Loader2, LogIn, ShieldCheck } from "lucide-react";
import { api } from "./api";

export default function Login({ onSignedIn, notice }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const [slow, setSlow] = useState(false);

  async function handleSubmit(e) {
    e.preventDefault();
    setError("");
    setBusy(true);
    // A free-plan server sleeps when idle and takes up to a minute to wake.
    const slowTimer = setTimeout(() => setSlow(true), 4000);
    try {
      const data = await api.login(username, password);
      onSignedIn({ username: data.username, name: data.name });
    } catch (err) {
      setError(err.status === 401 ? "Wrong username or password." : err.message);
      setPassword("");
    } finally {
      clearTimeout(slowTimer);
      setSlow(false);
      setBusy(false);
    }
  }

  return (
    <div className="login-shell">
      <form className="panel login-card" onSubmit={handleSubmit}>
        <div className="login-brand">
          <ShieldCheck size={30} className="login-icon" />
          <div>
            <h1>Expense Voucher Verification</h1>
            <p>Desire Energy — Accounts</p>
          </div>
        </div>

        {notice && !error && (
          <div className="warn-box">
            <AlertCircle size={16} /> <span>{notice}</span>
          </div>
        )}

        <label className="field">
          <span>Username</span>
          <input
            autoFocus
            autoComplete="username"
            value={username}
            disabled={busy}
            onChange={(e) => setUsername(e.target.value)}
          />
        </label>

        <label className="field">
          <span>Password</span>
          <input
            type="password"
            autoComplete="current-password"
            value={password}
            disabled={busy}
            onChange={(e) => setPassword(e.target.value)}
          />
        </label>

        {busy && slow && (
          <div className="queue-box">
            <Loader2 size={16} className="spin" />
            <span>The server is waking up after being idle. This can take up to a minute.</span>
          </div>
        )}

        {error && (
          <div className="error-box">
            <AlertCircle size={16} /> <span>{error}</span>
          </div>
        )}

        <button className="btn-primary login-btn" type="submit" disabled={busy || !username || !password}>
          {busy ? <Loader2 size={16} className="spin" /> : <LogIn size={16} />} Sign in
        </button>

        <p className="muted login-help">No account? Ask the administrator to create one for you.</p>
      </form>
    </div>
  );
}
