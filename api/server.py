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
import queue
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from api.auth import create_access_token, get_current_user
from api.users import authenticate
from config import BASE_DIR, AppConfig, load_config
from main import run_verification
from modules.gemini_client import GeminiDocumentClient

logger = logging.getLogger(__name__)

REPORT_FILENAME = "Voucher_Verification_Report.xlsx"  # last run's vouchers only
ALL_REPORT_FILENAME = "Voucher_Verification_All.xlsx"  # every voucher ever checked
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


class RunState:
    """One verification run: who asked for it, where it is in the queue, its log."""

    def __init__(self, run_id: str, req: RunRequest, user: dict[str, str]) -> None:
        self.run_id = run_id
        self.req = req
        self.from_date = req.from_date.strip()
        self.till_date = req.till_date.strip()
        self.username = user["username"]
        self.started_by = user["name"]
        self.status = "queued"  # queued | running | completed | failed
        self.queued_at = datetime.now().isoformat(timespec="seconds")
        self.started_at = ""
        self.finished_at = ""
        self.progress: list[dict[str, str]] = []
        self.stats: dict[str, int] = {}
        self.report_path = ""
        self.error = ""
        self._lock = threading.Lock()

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
                "started_by": self.started_by,
                "queued_at": self.queued_at,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "progress": list(self.progress),
                "stats": dict(self.stats),
                "report_available": bool(self.report_path) and Path(self.report_path).exists(),
                "error": self.error,
            }
        snap.update(_queue_info(self))
        return snap


_runs: dict[str, RunState] = {}
_waiting: list[str] = []  # run ids in queue order (excludes the running one)
_active_run_id: str | None = None
_registry_lock = threading.Lock()
_queue: "queue.Queue[str]" = queue.Queue()
_worker: threading.Thread | None = None


def _queue_info(state: RunState) -> dict[str, Any]:
    with _registry_lock:
        active = _runs.get(_active_run_id) if _active_run_id else None
        position = _waiting.index(state.run_id) + 1 if state.run_id in _waiting else 0
    return {
        "queue_position": position,  # 1 = next to run; 0 = not waiting
        "runs_ahead": position - 1 + (1 if active is not None else 0) if position else 0,
        "running_now": (
            {"run_id": active.run_id, "started_by": active.started_by,
             "from_date": active.from_date, "till_date": active.till_date}
            if active is not None and active.run_id != state.run_id
            else None
        ),
    }


def _execute_run(state: RunState) -> None:
    """Run the pipeline for one queued run and record the outcome."""
    req = state.req
    try:
        result = run_verification(
            from_date=state.from_date,
            till_date=state.till_date,
            max_vouchers=req.max_vouchers,
            force_reprocess=req.force_reprocess,
            manual_login=req.manual_login,
            progress=state.log,
            report_name=f"Voucher_Verification_{state.run_id}.xlsx",
        )
        state.stats = result.get("stats", {})
        state.report_path = result.get("report_path", "")
        if result.get("ok"):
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


def _worker_loop() -> None:
    """Single worker: takes queued runs strictly in order, one at a time."""
    global _active_run_id
    while True:
        run_id = _queue.get()
        try:
            with _registry_lock:
                state = _runs.get(run_id)
                if run_id in _waiting:
                    _waiting.remove(run_id)
                _active_run_id = run_id
            if state is None:
                continue
            state.status = "running"
            state.started_at = datetime.now().isoformat(timespec="seconds")
            state.log(f"Started (requested by {state.started_by}).")
            _execute_run(state)
        finally:
            with _registry_lock:
                _active_run_id = None
            _queue.task_done()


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


class LoginRequest(BaseModel):
    username: str
    password: str


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------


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
    def health() -> dict[str, Any]:
        return {"status": "ok", "active_run_id": _active_run_id, "queued": len(_waiting)}

    # ---- signed-in users only ------------------------------------------

    api = APIRouter(prefix="/api", dependencies=[Depends(get_current_user)])

    @api.get("/auth/me")
    def me(user: dict[str, str] = Depends(get_current_user)) -> dict[str, str]:
        return user

    @api.get("/config")
    def get_config() -> dict[str, Any]:
        """Everything the run screen needs to render before a run starts."""
        c = cfg()
        all_path = c.paths.output_dir / ALL_REPORT_FILENAME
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
        }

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
        state.log(f"Queued by {state.started_by} for {state.from_date} to {state.till_date}.")
        _ensure_worker()
        _queue.put(run_id)
        snap = state.snapshot()
        return {"run_id": run_id, "status": snap["status"], "queue_position": snap["queue_position"]}

    @api.get("/run/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        """Poll a run's status, queue position and progress log."""
        state = _runs.get(run_id)
        if state is None:
            raise HTTPException(status_code=404, detail=f"No run found with id {run_id}.")
        return state.snapshot()

    @api.get("/runs")
    def list_runs() -> dict[str, Any]:
        """Runs since the server started, newest first (queued and running included)."""
        items = [s.snapshot() for s in _runs.values()]
        items.sort(key=lambda s: s["queued_at"], reverse=True)
        for item in items:
            item.pop("progress", None)
        return {"items": items, "active_run_id": _active_run_id, "queued": len(_waiting)}

    @api.get("/run/{run_id}/report")
    def download_run_report(run_id: str) -> FileResponse:
        """The report for one run: only the vouchers in that run's date range."""
        state = _runs.get(run_id)
        if state is None or not state.report_path or not Path(state.report_path).exists():
            raise HTTPException(status_code=404, detail="This run has no report yet.")
        return FileResponse(path=state.report_path, filename=REPORT_FILENAME, media_type=XLSX)

    @api.get("/report/download")
    def download_report(scope: str = "all") -> FileResponse:
        """scope=all: every voucher checked so far. scope=run: the most recent run's report."""
        name = ALL_REPORT_FILENAME if scope == "all" else REPORT_FILENAME
        report_path: Path = cfg().paths.output_dir / name
        if not report_path.exists():
            raise HTTPException(status_code=404, detail="No report has been generated yet. Run a verification first.")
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
