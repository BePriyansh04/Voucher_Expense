"""The cached employee list behind the run screen's Name picker."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import api.server as server
import erp.fetch_vouchers as fv
from modules import employee_directory as ed
from tests.test_employee_filter import OPTIONS, FakePage, FakeSelect


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    from config import load_config

    return load_config()


# ------------------------------------------------------------------ parsing


def test_options_become_entries_with_the_code_split_out() -> None:
    entries = ed.to_entries(OPTIONS)
    assert len(entries) == len(OPTIONS) - 1  # <ALL> dropped
    first = entries[0]
    assert first["label"] == "AAKANKSHA SHARMA - 2329"
    assert first["code"] == "2329" and first["name"] == "AAKANKSHA SHARMA"
    # Runs are filtered by the code, which is unambiguous even for namesakes.
    assert first["filter"] == "2329"
    assert [e["label"] for e in entries][:2] == [o[1] for o in OPTIONS[1:3]]  # iERP's order kept


def test_namesakes_are_kept_as_separate_entries() -> None:
    labels = [e["label"] for e in ed.to_entries(OPTIONS)]
    assert "ABHISHEK VERMA - 2833" in labels and "ABHISHEK VERMA - 2132" in labels
    codes = [e["filter"] for e in ed.to_entries(OPTIONS) if e["name"] == "ABHISHEK VERMA"]
    assert sorted(codes) == ["2132", "2833"]


def test_placeholders_and_duplicates_are_dropped() -> None:
    entries = ed.to_entries([("", "<ALL>"), ("", "Select"), ("7", "A - 7"), ("7", "A - 7"), ("8", " B  -  8 ")])
    assert [(e["value"], e["label"]) for e in entries] == [("7", "A - 7"), ("8", "B - 8")]


def test_entry_without_a_code_still_usable() -> None:
    entry = ed.to_entries([("x", "SOMEONE NO CODE")])[0]
    assert entry["code"] == "" and entry["filter"] == "SOMEONE NO CODE"


# -------------------------------------------------------------------- cache


def test_save_then_load_round_trip(cfg) -> None:
    assert ed.load(cfg)["count"] == 0
    saved = ed.save(cfg, OPTIONS)
    assert saved["count"] == len(OPTIONS) - 1 and saved["fetched_at"]
    again = ed.load(cfg)
    assert again["count"] == saved["count"]
    assert again["employees"][0]["label"] == "AAKANKSHA SHARMA - 2329"


def test_a_single_entry_list_never_wipes_a_full_one(cfg) -> None:
    """Before the page is ready iERP shows only the signed-in user; saving that
    would leave the picker with one name."""
    ed.save(cfg, OPTIONS)
    ed.save(cfg, [("2154", "ROHIT BURMAN - 2154")])
    assert ed.load(cfg)["count"] == len(OPTIONS) - 1


def test_empty_options_are_ignored(cfg) -> None:
    ed.save(cfg, OPTIONS)
    ed.save(cfg, [])
    assert ed.load(cfg)["count"] == len(OPTIONS) - 1


def test_corrupt_cache_reads_as_empty_not_a_crash(cfg) -> None:
    ed.cache_path(cfg).write_text("{not json", encoding="utf-8")
    assert ed.load(cfg) == {"employees": [], "fetched_at": "", "count": 0}


def test_every_run_refreshes_the_list_for_free(cfg) -> None:
    """select_employee already reads the whole dropdown, so a run keeps the
    picker current without any extra work against iERP."""
    fv.select_employee(FakePage(FakeSelect(value="2154")), cfg, None)
    assert ed.load(cfg)["count"] == len(OPTIONS) - 1


def test_a_cache_failure_never_breaks_a_run(cfg, monkeypatch) -> None:
    monkeypatch.setattr(ed, "save", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert fv.select_employee(FakePage(FakeSelect(value="")), cfg, "2572") == "ABHISHEK GAUTAM - 2572"


# ---------------------------------------------------------------------- API


@pytest.fixture()
def client(tmp_path: Path, monkeypatch):
    import api.auth as auth
    import api.users as users

    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("ERP_USERNAME", "u")
    monkeypatch.setenv("ERP_PASSWORD", "p")
    monkeypatch.setenv("APP_SECRET_KEY", "")
    monkeypatch.setattr(users, "USERS_FILE", tmp_path / "users.json")
    monkeypatch.setattr(auth, "_SECRET_FILE", tmp_path / ".secret")
    monkeypatch.setattr(server, "_runs", {})
    monkeypatch.setattr(server, "_waiting", [])
    monkeypatch.setattr(server, "_employee_jobs", {})
    monkeypatch.setattr(server, "_latest_employee_job", None)
    users.set_user("asha", "asha-pass-1", "Asha Verma")
    with TestClient(server.create_app()) as c:
        res = c.post("/api/auth/login", json={"username": "asha", "password": "asha-pass-1"})
        c.headers.update({"Authorization": f"Bearer {res.json()['access_token']}"})
        yield c


def test_employee_list_needs_sign_in(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    with TestClient(server.create_app()) as anon:
        assert anon.get("/api/employees").status_code == 401
        assert anon.post("/api/employees/refresh").status_code == 401


def test_endpoint_serves_the_cached_list(client: TestClient, tmp_path: Path) -> None:
    empty = client.get("/api/employees").json()
    assert empty["count"] == 0 and empty["employees"] == []

    from config import load_config

    ed.save(load_config(), OPTIONS)
    data = client.get("/api/employees").json()
    assert data["count"] == len(OPTIONS) - 1
    assert data["employees"][0]["label"] == "AAKANKSHA SHARMA - 2329"
    assert data["fetched_at"]


def test_refresh_is_queued_on_the_one_erp_worker(client: TestClient, monkeypatch) -> None:
    """A refresh drives a browser, so it must wait for any running verification
    instead of opening a second iERP session."""
    busy, released = threading.Event(), threading.Event()
    order: list[str] = []

    def slow_run(**kw):
        order.append("run-start")
        busy.set()
        released.wait(timeout=10)
        order.append("run-end")
        return {"ok": True, "stats": {}, "report_path": "", "error": ""}

    def refresh(cfg, progress=None):
        order.append("refresh")
        return {"count": 3, "fetched_at": "now"}

    monkeypatch.setattr(server, "run_verification", slow_run)
    monkeypatch.setattr(server.employee_directory, "refresh_from_erp", refresh)

    client.post("/api/run", json={"from_date": "01-Dec-2026", "till_date": "02-Dec-2026"})
    assert busy.wait(timeout=5)
    job = client.post("/api/employees/refresh").json()
    assert job["status"] == "queued"
    assert order == ["run-start"]  # the refresh has NOT jumped the queue

    released.set()
    for _ in range(100):
        if client.get("/api/employees").json()["refresh"].get("status") == "completed":
            break
        time.sleep(0.05)
    assert order == ["run-start", "run-end", "refresh"]


def test_two_refreshes_do_not_stack_up(client: TestClient, monkeypatch) -> None:
    gate = threading.Event()
    monkeypatch.setattr(server.employee_directory, "refresh_from_erp",
                        lambda cfg, progress=None: (gate.wait(timeout=10), {"count": 1, "fetched_at": "now"})[1])
    first = client.post("/api/employees/refresh").json()
    second = client.post("/api/employees/refresh").json()
    assert second["already_running"] is True and second["job_id"] == first["job_id"]
    gate.set()


def test_a_failed_refresh_is_reported(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(server.employee_directory, "refresh_from_erp",
                        lambda cfg, progress=None: (_ for _ in ()).throw(RuntimeError("iERP login failed")))
    client.post("/api/employees/refresh")
    for _ in range(100):
        state = client.get("/api/employees").json()["refresh"]
        if state.get("status") in ("completed", "failed"):
            break
        time.sleep(0.05)
    assert state["status"] == "failed" and "iERP login failed" in state["error"]


# ------------------------------------------------- first read with no cache


def test_asking_for_the_list_never_starts_an_erp_session(client: TestClient, monkeypatch) -> None:
    """Opening the run screen must not cost an iERP login.

    It used to: an empty cache made this endpoint queue a read, which held the
    one ERP worker for minutes, so a run started moments later waited behind
    it for no reason the user could see.
    """
    started: list[int] = []
    monkeypatch.setattr(server.employee_directory, "refresh_from_erp",
                        lambda cfg, progress=None: (started.append(1), {"count": 3, "fetched_at": "now"})[1])

    for _ in range(20):
        body = client.get("/api/employees").json()
        assert body["count"] == 0
        time.sleep(0.02)
    assert started == [], "reading the list must not drive a browser"


def test_a_browser_can_hand_the_list_back(client: TestClient, monkeypatch) -> None:
    """The cheap fix for a host with no disk: whoever still has the list gives
    it back, and no iERP login is needed at all."""
    started: list[int] = []
    monkeypatch.setattr(server.employee_directory, "refresh_from_erp",
                        lambda cfg, progress=None: (started.append(1), {"count": 0, "fetched_at": ""})[1])

    kept = [{"value": v, "label": t} for v, t in OPTIONS[1:]]  # as a browser stored them
    res = client.post("/api/employees/restore", json={"employees": kept})
    assert res.status_code == 200
    assert res.json()["count"] == len(OPTIONS) - 1

    body = client.get("/api/employees").json()
    assert body["count"] == len(OPTIONS) - 1
    assert body["employees"][0]["label"] == "AAKANKSHA SHARMA - 2329"
    assert started == [], "restoring must not need iERP"


def test_a_restored_list_is_re_parsed_not_taken_on_trust(client: TestClient) -> None:
    """Only the label is used; the code, name and filter value come from this
    server's own parsing, so a browser cannot inject a mismatched pairing."""
    client.post("/api/employees/restore", json={"employees": [
        {"value": "99", "label": "REAL PERSON - 2833", "code": "0000", "filter": "0000", "name": "SOMEONE ELSE"},
    ]})
    entry = client.get("/api/employees").json()["employees"][0]
    assert entry["code"] == "2833" and entry["filter"] == "2833"
    assert entry["name"] == "REAL PERSON"


def test_restoring_nothing_is_rejected(client: TestClient) -> None:
    assert client.post("/api/employees/restore", json={"employees": []}).status_code == 400


def test_restore_needs_sign_in(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    with TestClient(server.create_app()) as anon:
        res = anon.post("/api/employees/restore", json={"employees": [{"value": "1", "label": "A - 1"}]})
        assert res.status_code == 401


def test_a_failed_refresh_is_reported(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(server.employee_directory, "refresh_from_erp",
                        lambda cfg, progress=None: (_ for _ in ()).throw(RuntimeError("iERP login failed")))
    client.post("/api/employees/refresh")
    for _ in range(100):
        state = client.get("/api/employees").json()["refresh"]
        if state.get("status") in ("completed", "failed"):
            break
        time.sleep(0.05)
    assert state["status"] == "failed" and "iERP login failed" in state["error"]


# -------------------------------------------- what a queued run is waiting for


def test_a_run_behind_an_employee_read_is_told_so(client: TestClient, monkeypatch) -> None:
    """The reported bug: "why am I queued, no one is using this?"

    The employee-list read holds the same single ERP login for minutes. It was
    invisible in the queue information, so a run waiting behind one showed as
    queued with nothing running at all - which reads as a stuck server.
    """
    busy, release = threading.Event(), threading.Event()

    def slow_refresh(cfg, progress=None):
        busy.set()
        release.wait(timeout=10)
        return {"count": 3, "fetched_at": "now"}

    monkeypatch.setattr(server.employee_directory, "refresh_from_erp", slow_refresh)
    monkeypatch.setattr(server, "run_verification",
                        lambda **kw: {"ok": True, "stats": {}, "report_path": "", "error": ""})

    client.post("/api/employees/refresh")
    assert busy.wait(timeout=5), "the employee read never started"

    run_id = client.post("/api/run", json={"from_date": "01-Dec-2026", "till_date": "02-Dec-2026"}).json()["run_id"]
    snap = client.get(f"/api/run/{run_id}").json()

    assert snap["status"] == "queued"
    assert snap["running_now"] is not None, "a queued run must say what is holding the queue"
    assert snap["running_now"]["kind"] == "employees"
    assert "employee list" in snap["running_now"]["what"]
    assert snap["runs_ahead"] == 1
    release.set()


def test_a_run_jumps_ahead_of_a_queued_employee_read(client: TestClient, monkeypatch) -> None:
    """A run is something a person asked for and is watching. The list read is a
    convenience this server starts by itself, so it waits."""
    order: list[str] = []
    gate = threading.Event()

    def first_job(**_kw):
        gate.wait(timeout=10)  # hold the worker so both others queue up behind
        order.append("first")
        return {"ok": True, "stats": {}, "report_path": "", "error": ""}

    monkeypatch.setattr(server, "run_verification", first_job)
    monkeypatch.setattr(server.employee_directory, "refresh_from_erp",
                        lambda cfg, progress=None: (order.append("employees"), {"count": 1, "fetched_at": "now"})[1])

    client.post("/api/run", json={"from_date": "01-Dec-2026", "till_date": "02-Dec-2026"})
    time.sleep(0.2)
    client.post("/api/employees/refresh")          # queued second...
    monkeypatch.setattr(server, "run_verification",
                        lambda **kw: (order.append("second-run"), {"ok": True, "stats": {}, "report_path": "", "error": ""})[1])
    client.post("/api/run", json={"from_date": "03-Dec-2026", "till_date": "04-Dec-2026"})  # ...third
    gate.set()

    for _ in range(100):
        if len(order) >= 3:
            break
        time.sleep(0.05)
    assert order == ["first", "second-run", "employees"], f"runs must go first, got {order}"


def test_runs_still_run_in_the_order_they_were_asked_for(client: TestClient, monkeypatch) -> None:
    """Priority must not disturb FIFO among runs: duplicate detection needs each
    voucher checked against every earlier one."""
    order: list[str] = []
    gate = threading.Event()

    def record(**kw):
        if not order:
            gate.wait(timeout=10)
        order.append(kw["from_date"])
        return {"ok": True, "stats": {}, "report_path": "", "error": ""}

    monkeypatch.setattr(server, "run_verification", record)
    for day in ("01-Dec-2026", "02-Dec-2026", "03-Dec-2026"):
        client.post("/api/run", json={"from_date": day, "till_date": day})
        time.sleep(0.05)
    gate.set()

    for _ in range(100):
        if len(order) >= 3:
            break
        time.sleep(0.05)
    assert order == ["01-Dec-2026", "02-Dec-2026", "03-Dec-2026"]
