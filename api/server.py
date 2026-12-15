"""FastAPI server for the Desire Energy AI Expense Voucher Verification Agent.

Users sign in, pick a date range, and start a run of the SAME pipeline that
`python main.py` runs. Runs from all users go into one first-in-first-out queue
and execute one at a time: each run drives a real browser session against Desire
iERP with one ERP login, and duplicate detection needs vouchers checked in order.

It deliberately does not store, display or invent any voucher data of its own --
every number the UI shows comes from an actual Desire iERP run.
"""

from __future__ import annotations

import logging
import os
import itertools
import queue
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from api.auth import create_access_token, get_current_user
from api.users import authenticate
from config import BASE_DIR, AppConfig, load_config
from modules import employee_directory
from modules.run_killer import kill_browser
from main import (
    ALL_REPORT_NAME,
    RUN_REPORT_NAME,
    TOUR_ALL_REPORT_NAME,
    TOUR_RUN_REPORT_NAME,
    run_verification,
)
from modules.excel_report import build_report_rows_from_db, generate_verification_report
from modules.gemini_client import GeminiDocumentClient

logger = logging.getLogger(__name__)

REPORT_FILENAME = RUN_REPORT_NAME  # last cash run's vouchers only
ALL_REPORT_FILENAME = ALL_REPORT_NAME  # every cash voucher ever checked
TOUR_REPORT_FILENAME = TOUR_RUN_REPORT_NAME  # last tour run's vouchers only
TOUR_ALL_REPORT_FILENAME = TOUR_ALL_REPORT_NAME  # every tour voucher ever checked
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
FRONTEND_DIST = BASE_DIR / "frontend" / "dist"


# ---------------------------------------------------------------------------
# Run registry and queue
# ---------------------------------------------------------------------------


class RunRequest(BaseModel):
    """Date range the user picked in the UI."""

    from_date: str = Field(..., description="Start date, dd-MMM-yyyy e.g. 01-Nov-2026")
    till_date: str = Field(..., description="End date, dd-MMM-yyyy e.g. 27-Nov-2026")
    max_vouchers: int | None = Field(default=None, description="Optional cap, useful for a quick trial run.")
    force_reprocess: bool = Field(default=False, description="Re-verify vouchers even if unchanged.")
    manual_login: bool = Field(default=False, description="Pause in the browser for manual login / OTP.")
    employee: str | None = Field(
        default=None, max_length=120,
        description="Only this employee: ERP code (e.g. 2572) or name as in iERP. Blank = all employees.",
    )
    voucher_kind: Literal["cash", "tour"] = Field(
        default="cash", description="cash = Cash Payment vouchers; tour = Tour Expense vouchers (TA/DA Policy)."
    )


class RunState:
    """One verification run: who asked for it, where it is in the queue, its log."""

    def __init__(self, run_id: str, req: RunRequest, user: dict[str, str]) -> None:
        self.run_id = run_id
        self.req = req
        self.from_date = req.from_date.strip()
        self.till_date = req.till_date.strip()
        self.username = user["username"]
        self.started_by = user["name"]
        self.status = "queued"  # queued | running | completed | failed | cancelled
        self.queued_at = datetime.now().isoformat(timespec="seconds")
        self.started_at = ""
        self.finished_at = ""
        self.progress: list[dict[str, str]] = []
        self.stats: dict[str, int] = {}
        self.report_path = ""
        self.error = ""
        self.notice = ""  # finished, but with something the user must know
        # Set when the user asks this run to stop. The run itself reads it
        # between vouchers; nothing here interrupts a call already in flight.
        self.stop_requested = threading.Event()
        self.stopped_by = ""
        self._lock = threading.Lock()

    def request_stop(self, who: str) -> int:
        """Stop this run now. Returns how many browser processes were killed.

        The flag alone is not enough. It is only read between vouchers, and a
        single iERP page load is allowed two minutes, so a run told to stop
        during one would keep going for that long - which is not what the
        person who pressed Stop asked for.

        Killing the browser ends the Playwright call in flight immediately. The
        run then unwinds through its own error handling, sees that it was
        cancelled, and discards what it had checked. The flag is still set, so
        a run between vouchers - with no browser call to interrupt - stops too.
        """
        self.stop_requested.set()
        if not self.stopped_by:
            self.stopped_by = who
        if self.status != "running":
            return 0
        return kill_browser()

    def log(self, message: str) -> None:
        with self._lock:
            self.progress.append({"time": datetime.now().strftime("%H:%M:%S"), "message": message})
        logger.info("[run %s] %s", self.run_id, message)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            snap = {
                "run_id": self.run_id,
                "status": self.status,
                "from_date": self.from_date,
                "till_date": self.till_date,
                "voucher_kind": self.req.voucher_kind,
                "employee": (self.req.employee or "").strip(),
                "started_by": self.started_by,
                "queued_at": self.queued_at,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "progress": list(self.progress),
                "stats": dict(self.stats),
                "report_available": bool(self.report_path) and Path(self.report_path).exists(),
                "error": self.error,
                "notice": self.notice,
                "stopping": self.stop_requested.is_set() and self.status == "running",
                "stopped_by": self.stopped_by,
            }
        snap.update(_queue_info(self))
        return snap


_runs: dict[str, RunState] = {}
_waiting: list[str] = []  # run ids in queue order (excludes the running one)
_active_run_id: str | None = None
# What the single worker is busy with right now, whatever kind of job it is.
# `_active_run_id` only ever names a verification run, so on its own it cannot
# explain why a run is waiting behind an employee-list read.
_active_job: dict[str, str] | None = None
_registry_lock = threading.Lock()

# Verification runs are served before employee-list reads. A run is something a
# person asked for and is watching; the list read is a convenience this server
# starts by itself, and it holds the one ERP login for minutes. Within the same
# kind the order is still first-in-first-out, which verification depends on:
# duplicate detection must see earlier vouchers before later ones.
RUN_PRIORITY, EMPLOYEE_PRIORITY = 0, 1
_queue: "queue.PriorityQueue[tuple[int, int, str, str]]" = queue.PriorityQueue()
_queue_sequence = itertools.count()
_worker: threading.Thread | None = None
_employee_jobs: dict[str, dict[str, Any]] = {}
_latest_employee_job: str | None = None


def _queue_info(state: RunState) -> dict[str, Any]:
    """Where this run is in the queue, and what it is waiting for.

    "What it is waiting for" has to cover every kind of job, not just other
    runs. The employee-list read uses the same single ERP login and can hold it
    for minutes, so a run sitting behind one used to be shown as queued with
    nothing running - which reads as the server being stuck.
    """
    with _registry_lock:
        active = _runs.get(_active_run_id) if _active_run_id else None
        job = dict(_active_job) if _active_job else None
        position = _waiting.index(state.run_id) + 1 if state.run_id in _waiting else 0

    mine = job is not None and job.get("id") == state.run_id
    running_now = None
    if job is not None and not mine:
        if active is not None and active.run_id != state.run_id:
            running_now = {
                "kind": "run",
                "run_id": active.run_id,
                "started_by": active.started_by,
                "from_date": active.from_date,
                "till_date": active.till_date,
                "voucher_kind": active.req.voucher_kind,
                "what": (
                    f"{active.started_by}'s "
                    f"{'Tour Expense' if active.req.voucher_kind == 'tour' else 'Cash Payment'} run "
                    f"for {active.from_date} to {active.till_date}"
                ),
                "started_at": job.get("started_at", ""),
            }
        else:
            running_now = {
                "kind": job.get("kind", "job"),
                "what": job.get("what", "another job"),
                "started_at": job.get("started_at", ""),
            }

    return {
        "queue_position": position,  # 1 = next to run; 0 = not waiting
        "runs_ahead": position - 1 + (1 if running_now is not None else 0) if position else 0,
        "running_now": running_now,
    }


def _lost_run_detail(run_id: str) -> str:
    """Why a run id the UI is polling is suddenly unknown.

    Runs live in this process's memory. If the instance is restarted - which
    the host does by itself when a health check fails or memory runs out - the
    queue starts empty and every id the UI holds stops existing. A bare "not
    found" sends people hunting for a bug in the id; the restart time is the
    actual answer.
    """
    started = SERVER_STARTED_AT.strftime("%d %b %Y %H:%M:%S")
    return (
        f"No run found with id {run_id}. This server started at {started}; runs are held in "
        "memory, so a restart ends any run that was going and forgets its id. Start the run again."
    )


def _execute_run(state: RunState) -> None:
    """Run the pipeline for one queued run and record the outcome."""
    req = state.req
    report_prefix = "Tour_Expense_Verification" if req.voucher_kind == "tour" else "Voucher_Verification"
    try:
        result = run_verification(
            from_date=state.from_date,
            till_date=state.till_date,
            max_vouchers=req.max_vouchers,
            force_reprocess=req.force_reprocess,
            manual_login=req.manual_login,
            progress=state.log,
            report_name=f"{report_prefix}_{state.run_id}.xlsx",
            voucher_kind=req.voucher_kind,
            employee=(req.employee or "").strip() or None,
            cancelled=state.stop_requested.is_set,
        )
        state.stats = result.get("stats", {})
        state.report_path = result.get("report_path", "")
        state.notice = result.get("notice", "")
        if result.get("cancelled"):
            state.status = "cancelled"
        elif result.get("ok"):
            state.status = "completed"
        else:
            state.status = "failed"
            state.error = result.get("error", "Run failed.")
    except Exception as exc:  # noqa: BLE001 - surface any failure to the UI
        logger.exception("Verification run %s crashed", state.run_id)
        state.status = "failed"
        state.error = f"{type(exc).__name__}: {exc}"
        state.log(f"Run failed: {exc}")
    finally:
        state.finished_at = datetime.now().isoformat(timespec="seconds")


def _queue_employee_refresh(user: dict[str, str]) -> dict[str, Any]:
    """Put an employee-list read on the worker queue, unless one is already on it."""
    global _latest_employee_job
    with _registry_lock:
        existing = _employee_jobs.get(_latest_employee_job or "")
        if existing and existing["status"] in ("queued", "running"):
            return {"job_id": existing["job_id"], "status": existing["status"], "already_running": True}

        job_id = uuid.uuid4().hex[:12]
        messages: list[str] = []
        job: dict[str, Any] = {
            "job_id": job_id,
            "status": "queued",
            "requested_by": user["name"],
            "queued_at": datetime.now().isoformat(timespec="seconds"),
            "finished_at": "",
            "error": "",
            "count": 0,
            "messages": messages,
            "log": lambda m: (messages.append(m), logger.info("[employees %s] %s", job_id, m))[0],
        }
        _employee_jobs[job_id] = job
        _latest_employee_job = job_id
    _ensure_worker()
    _queue.put((EMPLOYEE_PRIORITY, next(_queue_sequence), "employees", job_id))
    return {"job_id": job_id, "status": "queued", "already_running": False}


def cfg_for_jobs() -> AppConfig:
    """Config for work running on the queue worker, outside any request."""
    return load_config()


def _execute_employee_refresh(job_id: str) -> None:
    """Re-read iERP's Name dropdown into the cache the UI's picker reads."""
    job = _employee_jobs.get(job_id)
    if job is None:
        return
    job["status"] = "running"
    try:
        result = employee_directory.refresh_from_erp(cfg_for_jobs(), progress=job["log"])
        job.update(status="completed", count=result["count"], fetched_at=result["fetched_at"])
    except Exception as exc:  # noqa: BLE001 - shown to whoever asked for it
        logger.exception("Employee list refresh %s failed", job_id)
        job.update(status="failed", error=f"{type(exc).__name__}: {exc}")
    finally:
        job["finished_at"] = datetime.now().isoformat(timespec="seconds")


def _worker_loop() -> None:
    """Single worker: one ERP browser session at a time, in queue order.

    Verification runs and employee-list refreshes share it, because both drive
    the same iERP login.
    """
    global _active_run_id, _active_job
    while True:
        _priority, _seq, kind, item_id = _queue.get()
        try:
            if kind == "employees":
                _set_active_job(kind, item_id, "reading the employee list from iERP")
                _execute_employee_refresh(item_id)
                continue
            with _registry_lock:
                state = _runs.get(item_id)
                if item_id in _waiting:
                    _waiting.remove(item_id)
                _active_run_id = item_id
            if state is None:
                continue
            if state.stop_requested.is_set():
                # Stopped while it was still waiting, so it never runs at all.
                state.status = "cancelled"
                state.finished_at = datetime.now().isoformat(timespec="seconds")
                state.notice = "Stopped before it started; nothing was fetched."
                state.log(f"Stopped by {state.stopped_by} before it started.")
                continue
            _set_active_job(kind, item_id, "a verification run")
            state.status = "running"
            state.started_at = datetime.now().isoformat(timespec="seconds")
            state.log(f"Started (requested by {state.started_by}).")
            _execute_run(state)
        finally:
            with _registry_lock:
                _active_run_id = None
                _active_job = None
            _queue.task_done()


def _set_active_job(kind: str, item_id: str, what: str) -> None:
    global _active_job
    with _registry_lock:
        _active_job = {
            "kind": kind,
            "id": item_id,
            "what": what,
            "started_at": datetime.now().isoformat(timespec="seconds"),
        }


def _ensure_worker() -> None:
    global _worker
    with _registry_lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_worker_loop, name="verify-worker", daemon=True)
            _worker.start()


def _parse_erp_date(value: str, date_format: str, field_name: str) -> datetime:
    try:
        return datetime.strptime(value.strip(), date_format)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=(
                f"{field_name} must be in {date_format.replace('%d', 'dd').replace('%b', 'MMM').replace('%Y', 'yyyy')} "
                f"format, for example 01-Nov-2026. Received: {value!r}."
            ),
        ) from exc


class RestoredEmployee(BaseModel):
    """One entry as a browser kept it. Only these two fields are read; the code
    and name are re-derived from the label by this server."""

    value: str = Field(default="", max_length=120)
    label: str = Field(..., max_length=200)


class RestoreEmployeesRequest(BaseModel):
    employees: list[RestoredEmployee] = Field(..., max_length=20000)


class LoginRequest(BaseModel):
    username: str
    password: str


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------


SERVER_STARTED_AT = datetime.now()
_environment_cache: dict[str, Any] | None = None


def environment_report() -> dict[str, Any]:
    """What this box is actually running. Logged at startup and served by
    /api/environment, so "it works on my laptop" can be checked rather than
    argued: compare these numbers between the two machines.

    Computed once. It describes the running process, which cannot change while
    that process lives, and /api/health must never wait on work like this.
    """
    global _environment_cache
    if _environment_cache is not None:
        return _environment_cache

    import platform

    from importlib.metadata import PackageNotFoundError, version

    def ver(name: str) -> str:
        try:
            return version(name)
        except PackageNotFoundError:
            return "missing"

    c = load_config()
    _environment_cache = {
        "python": platform.python_version(),
        "platform": platform.system(),
        "playwright": ver("playwright"),
        "google_genai": ver("google-genai"),
        "erp_base_url": c.erp.base_url,
        "erp_headless": c.erp.headless,
        "erp_navigation_timeout_ms": c.erp.navigation_timeout_ms,
        "erp_slow_mo_ms": c.erp.slow_mo_ms,
        "erp_block_heavy_resources": c.erp.block_heavy_resources,
        "erp_restart_browser_every": c.erp.restart_browser_every,
        "gemini_model": c.gemini.model,
        "gemini_max_concurrency": c.gemini.max_concurrency,
        "storage_dir": str(c.paths.storage_dir),
    }
    return _environment_cache


def create_app() -> FastAPI:
    app = FastAPI(
        title="Desire Energy - AI Expense Voucher Verification Agent",
        version="3.0.0",
        description="Sign in, pick a date range, verify vouchers from Desire iERP, download the Excel report.",
    )

    # Only needed when the UI is served by `npm run dev` (5173) / `npm run preview`
    # (4173). In production the UI is served by this app itself (same origin).
    default_origins = ["http://localhost:5173", "http://127.0.0.1:5173", "http://localhost:4173", "http://127.0.0.1:4173"]
    extra_origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=default_origins + extra_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    try:
        logger.info("Environment: %s", environment_report())
    except Exception as exc:  # noqa: BLE001 - never stop the app over a log line
        logger.warning("Could not read the environment report: %s", exc)

    def cfg() -> AppConfig:
        return load_config()

    # ---- public ---------------------------------------------------------

    @app.post("/api/auth/login")
    def login(body: LoginRequest) -> dict[str, Any]:
        name = authenticate(body.username, body.password)
        if name is None:
            raise HTTPException(status_code=401, detail="Wrong username or password.")
        username = body.username.strip().lower()
        logger.info("User %s signed in.", username)
        return {"access_token": create_access_token(username, name), "username": username, "name": name}

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        """Render pings this and replaces the instance if it does not answer in
        five seconds. So it reads variables already in memory and nothing else:
        no config file, no package metadata, no disk, and no handing the request
        to a worker thread that a busy run could leave it queued behind. A
        health check that does real work reports the host's load, not the app's
        health, and takes the service down with it.
        """
        return {
            "status": "ok",
            "active_run_id": _active_run_id,
            "queued": len(_waiting),
            "started_at": SERVER_STARTED_AT.isoformat(timespec="seconds"),
        }

    @app.get("/api/environment")
    def environment() -> dict[str, Any]:
        """Versions and settings of the machine serving this, for comparing a
        server against a laptop when the two behave differently."""
        return {"started_at": SERVER_STARTED_AT.isoformat(timespec="seconds"), **environment_report()}

    # ---- signed-in users only ------------------------------------------

    api = APIRouter(prefix="/api", dependencies=[Depends(get_current_user)])

    @api.get("/auth/me")
    def me(user: dict[str, str] = Depends(get_current_user)) -> dict[str, str]:
        return user

    @api.get("/config")
    def get_config() -> dict[str, Any]:
        """Everything the run screen needs to render before a run starts."""
        c = cfg()
        # Whether anything survives a restart. A SQLite file is only as durable
        # as the filesystem under it, and a container without a mounted disk
        # starts empty every time - so the UI must not promise that checked
        # vouchers are still there after a crash.
        persistent = not str(c.paths.database_url).startswith("sqlite") or bool(
            os.getenv("STORAGE_IS_PERSISTENT", "").strip().lower() in {"1", "true", "yes"}
        )
        all_path = c.paths.output_dir / ALL_REPORT_FILENAME
        tour_all_path = c.paths.output_dir / TOUR_ALL_REPORT_FILENAME
        today = datetime.now()
        return {
            "erp_base_url": c.erp.base_url,
            "erp_username": c.erp.username or "",
            "erp_credentials_set": bool(c.erp.username and c.erp.password),
            "erp_year": c.erp.year,
            "date_format": c.erp.date_format,
            "gemini_enabled": c.gemini.enabled,
            "gemini_model": c.gemini.model,
            "gemini_key_set": bool(c.gemini.api_key),
            "default_from_date": (today - timedelta(days=7)).strftime(c.erp.date_format),
            "default_till_date": today.strftime(c.erp.date_format),
            "report_available": all_path.exists(),
            "report_modified": (
                datetime.fromtimestamp(all_path.stat().st_mtime).isoformat(timespec="seconds")
                if all_path.exists()
                else ""
            ),
            "persistent_storage": persistent,
            "tour_report_available": tour_all_path.exists(),
            "tour_report_modified": (
                datetime.fromtimestamp(tour_all_path.stat().st_mtime).isoformat(timespec="seconds")
                if tour_all_path.exists()
                else ""
            ),
        }

    @api.get("/employees")
    def list_employees() -> dict[str, Any]:
        """iERP's Name list for the run screen's picker, from the cache.

        This only reads. It used to queue an iERP read when it found the cache
        empty, which turned opening the run screen into a browser session that
        held the one ERP login for minutes - so a run started moments later sat
        behind it for no reason. Asking for the list is now never enough to
        start one: the caller decides, and usually does not need to, because a
        browser that already has the list can hand it straight back.
        """
        data = employee_directory.load(cfg())
        job = _employee_jobs.get(_latest_employee_job or "")
        return {
            "employees": data["employees"],
            "count": data["count"],
            "fetched_at": data["fetched_at"],
            "refresh": {k: v for k, v in (job or {}).items() if k != "log"},
        }

    @api.post("/employees/restore")
    def restore_employees(body: RestoreEmployeesRequest) -> dict[str, Any]:
        """Refill the cache from a copy a browser still has.

        A host with no disk loses this list on every restart, and reading it
        back from iERP costs a full login - minutes, during which no
        verification can run. But whoever is looking at the run screen usually
        still has the list, so the cheap fix is to let them give it back.

        The entries are rebuilt here from the label alone, so the ERP code and
        name come from this server's own parsing rather than being taken on
        trust. Nothing is decided from this list either: a run matches the
        chosen value against iERP's real dropdown and refuses anything
        ambiguous, so a wrong entry cannot send a run to the wrong person.
        """
        pairs = [(e.value, e.label) for e in body.employees if e.label.strip()]
        if not pairs:
            raise HTTPException(status_code=400, detail="No employees were sent.")
        result = employee_directory.save(cfg(), pairs)
        logger.info("Employee list restored from a browser: %d entries.", result["count"])
        return {"count": result["count"], "fetched_at": result["fetched_at"]}

    @api.post("/employees/refresh")
    def refresh_employees(user: dict[str, str] = Depends(get_current_user)) -> dict[str, Any]:
        """Queue a re-read of iERP's Name list. Returns at once; poll /employees.

        This drives a browser, so it waits for the one ERP worker and will sit
        behind any verification run. Only ask for it when nobody has the list.
        """
        return _queue_employee_refresh(user)

    @api.post("/run")
    def start_run(req: RunRequest, user: dict[str, str] = Depends(get_current_user)) -> dict[str, Any]:
        """Add a run to the queue. It starts as soon as the runs ahead of it finish."""
        c = cfg()
        start = _parse_erp_date(req.from_date, c.erp.date_format, "From date")
        end = _parse_erp_date(req.till_date, c.erp.date_format, "Till date")
        if start > end:
            raise HTTPException(status_code=400, detail="From date cannot be after Till date.")
        if not (c.erp.username and c.erp.password) and not req.manual_login:
            raise HTTPException(
                status_code=400,
                detail="ERP_USERNAME / ERP_PASSWORD are not set in .env. Set them, or tick 'Log in manually in the browser'.",
            )

        run_id = uuid.uuid4().hex[:12]
        state = RunState(run_id, req, user)
        with _registry_lock:
            _runs[run_id] = state
            _waiting.append(run_id)
        kind_label = "Tour Expense" if req.voucher_kind == "tour" else "Cash Payment"
        who = f" of employee {req.employee.strip()}" if (req.employee or "").strip() else ""
        state.log(f"Queued by {state.started_by}: {kind_label} vouchers{who}, {state.from_date} to {state.till_date}.")
        _ensure_worker()
        _queue.put((RUN_PRIORITY, next(_queue_sequence), "run", run_id))
        snap = state.snapshot()
        return {"run_id": run_id, "status": snap["status"], "queue_position": snap["queue_position"]}

    @api.get("/run/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        """Poll a run's status, queue position and progress log."""
        state = _runs.get(run_id)
        if state is None:
            raise HTTPException(status_code=404, detail=_lost_run_detail(run_id))
        return state.snapshot()

    @api.post("/run/{run_id}/stop")
    def stop_run(run_id: str, user: dict[str, str] = Depends(get_current_user)) -> dict[str, Any]:
        """Ask a run to stop. Returns at once; the run ends shortly afterwards.

        A run still in the queue never starts. A run already going finishes the
        voucher it is on - a browser step cannot be yanked out mid-navigation
        without leaving a half-downloaded voucher behind - and then stops and
        throws away what it had checked, so starting again begins at the first
        voucher.
        """
        state = _runs.get(run_id)
        if state is None:
            raise HTTPException(status_code=404, detail=_lost_run_detail(run_id))
        if state.status in {"completed", "failed", "cancelled"}:
            return {"run_id": run_id, "status": state.status,
                    "detail": f"This run already {state.status}; there is nothing to stop."}
        killed = state.request_stop(user["name"])
        state.log(
            f"Stop requested by {user['name']}."
            + (f" Browser ended ({killed} process(es))." if killed else "")
        )
        if state.status == "queued":
            # It has not started, so there is nothing to wind down. The worker
            # drops it when its turn comes; say so now rather than leaving the
            # user watching a run that will never move.
            return {"run_id": run_id, "status": "cancelled",
                    "detail": "Stopped before it started."}
        return {"run_id": run_id, "status": "stopping",
                "detail": "Browser stopped. Finishing the checks already under way, then discarding them."
                          if killed else "Stopping now."}

    @api.get("/runs")
    def list_runs() -> dict[str, Any]:
        """Runs since the server started, newest first (queued and running included)."""
        items = [s.snapshot() for s in _runs.values()]
        items.sort(key=lambda s: s["queued_at"], reverse=True)
        for item in items:
            item.pop("progress", None)
        return {
            "items": items,
            "active_run_id": _active_run_id,
            "queued": len(_waiting),
            "busy_with": dict(_active_job) if _active_job else None,
        }

    @api.get("/run/{run_id}/report")
    def download_run_report(run_id: str) -> FileResponse:
        """The report for one run: only the vouchers in that run's date range."""
        state = _runs.get(run_id)
        if state is None or not state.report_path or not Path(state.report_path).exists():
            raise HTTPException(status_code=404, detail="This run has no report yet.")
        filename = TOUR_REPORT_FILENAME if state.req.voucher_kind == "tour" else REPORT_FILENAME
        return FileResponse(path=state.report_path, filename=filename, media_type=XLSX)

    @api.get("/report/download")
    def download_report(
        scope: str = "all",
        voucher_kind: Literal["cash", "tour"] = "cash",
    ) -> FileResponse:
        """Separate full-history / latest-run reports for Cash Payment vs Tour Expense."""
        c = cfg()
        if voucher_kind == "tour":
            name = TOUR_ALL_REPORT_FILENAME if scope == "all" else TOUR_REPORT_FILENAME
        else:
            name = ALL_REPORT_FILENAME if scope == "all" else REPORT_FILENAME
        report_path: Path = c.paths.output_dir / name
        if not report_path.exists() and scope == "all" and c.paths.database_path.exists():
            rows, att_rows = build_report_rows_from_db(c.paths.database_path, voucher_kind=voucher_kind)
            if rows:
                report_path = generate_verification_report(
                    report_path, rows=rows, attachment_rows=att_rows, voucher_kind=voucher_kind
                )
        if not report_path.exists():
            raise HTTPException(
                status_code=404,
                detail=f"No {'Tour Expense' if voucher_kind == 'tour' else 'Cash Payment'} report has been generated yet. Run a verification first.",
            )
        return FileResponse(path=report_path, filename=name, media_type=XLSX)

    @api.get("/gemini/check")
    def gemini_check() -> dict[str, Any]:
        """Confirm the Gemini key and model work. Sends no voucher data."""
        return GeminiDocumentClient(cfg().gemini).check_connection()

    app.include_router(api)

    # ---- the built UI (production) --------------------------------------
    # `npm run build` writes frontend/dist; serving it here puts UI and API on
    # one address, so nobody needs the dev server or a hardcoded API URL.
    if FRONTEND_DIST.exists():
        app.mount("/", StaticFiles(directory=FRONTEND_DIST, html=True), name="ui")

    return app


app = create_app()
