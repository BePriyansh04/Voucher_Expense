"""Web API: sign-in, the run queue, validation, per-run reports.

The real pipeline drives a browser against live iERP, so `run_verification` is
replaced with a controllable fake. Sign-in, queueing, polling and downloads are
the real server code.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import api.auth as auth
import api.server as server
import api.users as users


@pytest.fixture()
def anon(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("ERP_USERNAME", "test-user")
    monkeypatch.setenv("ERP_PASSWORD", "test-pass")
    monkeypatch.setenv("APP_SECRET_KEY", "")
    monkeypatch.setattr(users, "USERS_FILE", tmp_path / "users.json")
    monkeypatch.setattr(auth, "_SECRET_FILE", tmp_path / ".app_secret")
    monkeypatch.setattr(server, "_runs", {})
    monkeypatch.setattr(server, "_waiting", [])
    monkeypatch.setattr(server, "_active_run_id", None)
    users.set_user("asha", "asha-pass-1", "Asha Verma")
    users.set_user("ravi", "ravi-pass-1", "Ravi Kumar")
    with TestClient(server.create_app()) as c:
        yield c


def _login(c: TestClient, username: str, password: str) -> dict:
    res = c.post("/api/auth/login", json={"username": username, "password": password})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


@pytest.fixture()
def client(anon):
    anon.headers.update(_login(anon, "asha", "asha-pass-1"))
    return anon


class FakePipeline:
    """Each run blocks until released, then writes its own report."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.release: dict[str, threading.Event] = {}
        self.order: list[str] = []
        self.running = 0
        self.max_parallel = 0
        self._lock = threading.Lock()

    def gate(self, from_date: str) -> threading.Event:
        return self.release.setdefault(from_date, threading.Event())

    def __call__(self, from_date, till_date, max_vouchers, force_reprocess, manual_login, progress, report_name,
                 voucher_kind="cash", employee=None, cancelled=None):
        self.cancelled = cancelled
        self.kinds = getattr(self, "kinds", []) + [voucher_kind]
        self.employees = getattr(self, "employees", []) + [employee]
        with self._lock:
            self.running += 1
            self.max_parallel = max(self.max_parallel, self.running)
            self.order.append(from_date)
        try:
            progress(f"Run started for {from_date} to {till_date}.")
            self.gate(from_date).wait(timeout=10)
            report = self.tmp_path / "output" / "runs" / report_name
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_bytes(f"PK report {from_date}".encode())
            progress("Report ready.")
            return {"ok": True, "stats": {"vouchers_retrieved": 2}, "report_path": str(report), "error": ""}
        finally:
            with self._lock:
                self.running -= 1


def _wait_for(c: TestClient, run_id: str, status: str) -> dict:
    snap = {}
    for _ in range(200):
        snap = c.get(f"/api/run/{run_id}").json()
        if snap["status"] == status:
            return snap
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} never reached {status}: {snap}")


# ------------------------------------------------------------------ sign-in


def test_everything_except_login_and_health_needs_sign_in(anon: TestClient) -> None:
    assert anon.get("/api/health").status_code == 200
    for path in ("/api/config", "/api/runs", "/api/run/x", "/api/report/download", "/api/gemini/check"):
        assert anon.get(path).status_code == 401, path
    assert anon.post("/api/run", json={"from_date": "20-Nov-2026", "till_date": "27-Nov-2026"}).status_code == 401
    bad = anon.get("/api/config", headers={"Authorization": "Bearer forged.token.value"})
    assert bad.status_code == 401


def test_login_rejects_wrong_password_and_unknown_user(anon: TestClient) -> None:
    assert anon.post("/api/auth/login", json={"username": "asha", "password": "nope"}).status_code == 401
    assert anon.post("/api/auth/login", json={"username": "ghost", "password": "x" * 10}).status_code == 401


def test_login_is_case_insensitive_on_username_and_returns_name(anon: TestClient) -> None:
    res = anon.post("/api/auth/login", json={"username": " ASHA ", "password": "asha-pass-1"})
    assert res.status_code == 200
    assert res.json()["name"] == "Asha Verma"
    me = anon.get("/api/auth/me", headers={"Authorization": f"Bearer {res.json()['access_token']}"}).json()
    assert me == {"username": "asha", "name": "Asha Verma"}


def test_passwords_are_stored_hashed(tmp_path: Path, anon) -> None:
    text = (tmp_path / "users.json").read_text()
    assert "asha-pass-1" not in text and "password_hash" in text


# ------------------------------------------------------------------- queue


def test_runs_from_several_users_queue_and_execute_one_at_a_time(anon, monkeypatch, tmp_path: Path) -> None:
    fake = FakePipeline(tmp_path)
    monkeypatch.setattr(server, "run_verification", fake)
    asha, ravi = _login(anon, "asha", "asha-pass-1"), _login(anon, "ravi", "ravi-pass-1")

    r1 = anon.post("/api/run", headers=asha, json={"from_date": "20-Nov-2026", "till_date": "21-Nov-2026"}).json()
    for _ in range(100):  # wait until Asha's first run is actually running
        if anon.get(f"/api/run/{r1['run_id']}", headers=asha).json()["status"] == "running":
            break
        time.sleep(0.05)
    r2 = anon.post("/api/run", headers=ravi, json={"from_date": "22-Nov-2026", "till_date": "23-Nov-2026"}).json()
    r3 = anon.post("/api/run", headers=asha, json={"from_date": "24-Nov-2026", "till_date": "25-Nov-2026"}).json()
    assert r2["status"] == "queued" and r2["queue_position"] == 1
    assert r3["queue_position"] == 2

    s3 = anon.get(f"/api/run/{r3['run_id']}", headers=asha).json()
    assert s3["runs_ahead"] == 2
    assert s3["running_now"]["started_by"] == "Asha Verma"
    assert s3["started_by"] == "Asha Verma"
    assert anon.get(f"/api/run/{r2['run_id']}", headers=asha).json()["started_by"] == "Ravi Kumar"

    for d in ("20-Nov-2026", "22-Nov-2026", "24-Nov-2026"):
        fake.gate(d).set()
    anon.headers.update(asha)
    for r in (r1, r2, r3):
        _wait_for(anon, r["run_id"], "completed")

    assert fake.order == ["20-Nov-2026", "22-Nov-2026", "24-Nov-2026"]
    assert fake.max_parallel == 1

    # Each run keeps its own report: Ravi's run did not overwrite Asha's.
    assert anon.get(f"/api/run/{r1['run_id']}/report").content == b"PK report 20-Nov-2026"
    assert anon.get(f"/api/run/{r2['run_id']}/report").content == b"PK report 22-Nov-2026"
    runs = anon.get("/api/runs").json()
    assert runs["active_run_id"] is None and runs["queued"] == 0 and len(runs["items"]) == 3


@pytest.mark.parametrize(
    "payload, fragment",
    [
        ({"from_date": "2026-11-01", "till_date": "27-Nov-2026"}, "dd-MMM-yyyy"),
        ({"from_date": "01-Nov-2026", "till_date": "31-Nov-2026"}, "dd-MMM-yyyy"),
        ({"from_date": "27-Nov-2026", "till_date": "01-Nov-2026"}, "cannot be after"),
    ],
)
def test_bad_dates_rejected(client: TestClient, payload: dict, fragment: str) -> None:
    res = client.post("/api/run", json=payload)
    assert res.status_code == 400
    assert fragment in res.json()["detail"]


def test_missing_erp_credentials_rejected_unless_manual_login(client: TestClient, monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ERP_PASSWORD", "")
    body = {"from_date": "20-Nov-2026", "till_date": "27-Nov-2026"}
    res = client.post("/api/run", json=body)
    assert res.status_code == 400 and "ERP_PASSWORD" in res.json()["detail"]

    fake = FakePipeline(tmp_path)
    fake.gate("20-Nov-2026").set()
    monkeypatch.setattr(server, "run_verification", fake)
    assert client.post("/api/run", json={**body, "manual_login": True}).status_code == 200


def test_crashed_run_reports_failure_and_queue_moves_on(client: TestClient, monkeypatch, tmp_path: Path) -> None:
    fake = FakePipeline(tmp_path)
    fake.gate("22-Nov-2026").set()

    def flaky(**kw):
        if kw["from_date"] == "20-Nov-2026":
            raise RuntimeError("iERP session expired")
        return fake(**kw)

    monkeypatch.setattr(server, "run_verification", flaky)
    bad = client.post("/api/run", json={"from_date": "20-Nov-2026", "till_date": "21-Nov-2026"}).json()
    good = client.post("/api/run", json={"from_date": "22-Nov-2026", "till_date": "23-Nov-2026"}).json()
    assert "iERP session expired" in _wait_for(client, bad["run_id"], "failed")["error"]
    _wait_for(client, good["run_id"], "completed")


def test_unknown_run_and_missing_report_404(client: TestClient) -> None:
    assert client.get("/api/run/doesnotexist").status_code == 404
    assert client.get("/api/run/doesnotexist/report").status_code == 404
    assert client.get("/api/report/download").status_code == 404


def test_config_after_sign_in(client: TestClient) -> None:
    cfg = client.get("/api/config").json()
    assert cfg["erp_credentials_set"] is True
    assert cfg["gemini_model"] == "gemini-3.8-flash"
    res = client.get("/api/gemini/check").json()
    assert res["ok"] is False and "GEMINI_API_KEY" in res["message"]



def test_voucher_kind_reaches_the_pipeline_and_snapshot(client: TestClient, monkeypatch, tmp_path: Path) -> None:
    fake = FakePipeline(tmp_path)
    fake.gate("04-Dec-2026").set()
    monkeypatch.setattr(server, "run_verification", fake)
    run = client.post("/api/run", json={"from_date": "04-Dec-2026", "till_date": "04-Dec-2026", "voucher_kind": "tour"}).json()
    snap = _wait_for(client, run["run_id"], "completed")
    assert snap["voucher_kind"] == "tour"
    assert fake.kinds == ["tour"]
    assert any("Tour Expense vouchers" in p["message"] for p in snap["progress"])
    bad = client.post("/api/run", json={"from_date": "04-Dec-2026", "till_date": "04-Dec-2026", "voucher_kind": "petrol"})
    assert bad.status_code == 422


def test_separate_cash_and_tour_report_downloads(client: TestClient, tmp_path: Path) -> None:
    out_dir = tmp_path / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / server.ALL_REPORT_FILENAME).write_bytes(b"CASH-ALL")
    (out_dir / server.TOUR_ALL_REPORT_FILENAME).write_bytes(b"TOUR-ALL")

    cfg = client.get("/api/config").json()
    assert cfg["report_available"] is True
    assert cfg["tour_report_available"] is True

    cash_res = client.get("/api/report/download?scope=all&voucher_kind=cash")
    assert cash_res.status_code == 200
    assert cash_res.content == b"CASH-ALL"
    assert server.ALL_REPORT_FILENAME in cash_res.headers["content-disposition"]

    tour_res = client.get("/api/report/download?scope=all&voucher_kind=tour")
    assert tour_res.status_code == 200
    assert tour_res.content == b"TOUR-ALL"
    assert server.TOUR_ALL_REPORT_FILENAME in tour_res.headers["content-disposition"]


# ------------------------------------------------- stopping a run in progress


def _wait_for(client: TestClient, run_id: str, status: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        snap = client.get(f"/api/run/{run_id}").json()
        if snap["status"] == status:
            return snap
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} never reached {status}: {snap}")


def test_a_running_run_is_asked_to_stop_and_reports_itself_cancelled(client: TestClient, monkeypatch) -> None:
    """Stop has to reach the pipeline, which only checks between vouchers. The
    run ends as "cancelled", not "completed": it did not do what was asked."""
    seen: dict[str, object] = {}
    started = threading.Event()

    def pipeline(**kw):
        seen["cancelled"] = kw["cancelled"]
        started.set()
        for _ in range(200):           # stand in for the voucher loop
            if kw["cancelled"]():
                return {"ok": True, "cancelled": True, "stats": {}, "report_path": "",
                        "error": "", "notice": "Stopped at your request after 3 of 90 voucher(s)."}
            time.sleep(0.02)
        raise AssertionError("the run was never told to stop")

    monkeypatch.setattr(server, "run_verification", pipeline)
    run_id = client.post("/api/run", json={"from_date": "01-Dec-2026", "till_date": "02-Dec-2026"}).json()["run_id"]
    assert started.wait(timeout=5)

    res = client.post(f"/api/run/{run_id}/stop")
    assert res.status_code == 200
    assert res.json()["status"] == "stopping"

    snap = _wait_for(client, run_id, "cancelled")
    assert "Stopped at your request" in snap["notice"]
    assert snap["report_available"] is False, "a cancelled run must not offer a report"


def test_a_queued_run_that_is_stopped_never_starts(client: TestClient, monkeypatch) -> None:
    """Nothing to wind down - but the worker must drop it rather than run it
    anyway when its turn comes."""
    ran: list[str] = []
    gate = threading.Event()

    def pipeline(**kw):
        ran.append(kw["from_date"])
        gate.wait(timeout=10)
        return {"ok": True, "stats": {}, "report_path": "", "error": ""}

    monkeypatch.setattr(server, "run_verification", pipeline)
    client.post("/api/run", json={"from_date": "01-Dec-2026", "till_date": "01-Dec-2026"})
    time.sleep(0.2)
    second = client.post("/api/run", json={"from_date": "02-Dec-2026", "till_date": "02-Dec-2026"}).json()["run_id"]

    assert client.get(f"/api/run/{second}").json()["status"] == "queued"
    assert client.post(f"/api/run/{second}/stop").json()["status"] == "cancelled"
    gate.set()

    snap = _wait_for(client, second, "cancelled")
    assert "before it started" in snap["notice"]
    assert "02-Dec-2026" not in ran, "a stopped run must never reach the pipeline"


def test_stopping_a_finished_run_changes_nothing(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(server, "run_verification",
                        lambda **kw: {"ok": True, "stats": {}, "report_path": "", "error": ""})
    run_id = client.post("/api/run", json={"from_date": "01-Dec-2026", "till_date": "01-Dec-2026"}).json()["run_id"]
    _wait_for(client, run_id, "completed")
    body = client.post(f"/api/run/{run_id}/stop").json()
    assert body["status"] == "completed"
    assert "nothing to stop" in body["detail"]


def test_stopping_an_unknown_run_is_a_404(client: TestClient) -> None:
    assert client.post("/api/run/doesnotexist/stop").status_code == 404


def test_stop_needs_sign_in(anon: TestClient) -> None:
    assert anon.post("/api/run/whatever/stop").status_code == 401
