"""Things that made the agent behave differently on the server than on a laptop.

The production failure on 09-Dec-2026 was:

    TimeoutError: Locator.click: Timeout 45000ms exceeded ...
    click action done - waiting for scheduled navigations to finish

The click had landed. Playwright was waiting for the postback iERP schedules
after it, and that wait - which lives *inside* click() - expired, so the
caller's own retry and error handling never ran. It passed locally only
because the office network answers faster than the timeout.
"""

from __future__ import annotations

import dataclasses
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import api.server as server
from erp.erp_client import click_postback, describe_page


class FakeLocator:
    def __init__(self, error: Exception | None = None):
        self.error, self.calls = error, []

    def click(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error


# --------------------------------------------------- the click that hung


def test_click_hands_the_navigation_wait_back_to_the_caller() -> None:
    """click() must not be left to wait for the postback itself."""
    loc = FakeLocator()
    click_postback(loc, "the Filter button", timeout_ms=9000)
    assert loc.calls == [{"no_wait_after": True, "timeout": 9000}]


def test_a_click_timeout_does_not_kill_the_run() -> None:
    """Exactly the production case: the click reports a timeout although it
    landed, so the caller must still get its turn to check where the page went."""
    loc = FakeLocator(TimeoutError("Locator.click: Timeout 45000ms exceeded"))
    click_postback(loc, "the Sign In button", timeout_ms=1000)  # must not raise
    assert loc.calls and loc.calls[0]["no_wait_after"] is True


def test_describe_page_survives_an_unreadable_page() -> None:
    ok = SimpleNamespace(url="https://ierp.invalid/x", title=lambda: "Desire")
    assert describe_page(ok) == "https://ierp.invalid/x ('Desire')"

    class Broken:
        url = "u"

        def title(self):
            raise RuntimeError("page closed")

    assert describe_page(Broken()) == "an unreadable page"


def test_every_erp_navigation_click_goes_through_the_helper() -> None:
    """A plain .click() on a control that posts back would reintroduce the bug.
    The only bare clicks left must be inside expect_page/expect_download, or on
    a text box that navigates nowhere."""
    allowed = {
        ("fetch_attachments.py", "paperclip.click()"),   # inside expect_page
        ("fetch_attachments.py", "trigger.click()"),     # inside expect_download
        ("login.py", "locator.click()"),                 # focuses a text input
    }
    found = set()
    for path in sorted(Path("erp").glob("*.py")):
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if re.search(r"\w\.click\(\)", stripped):
                found.add((path.name, stripped))
    assert found == allowed, f"unexpected bare .click(): {found - allowed}"


# ------------------------------------------------- environment differences


def test_dependencies_are_pinned_not_floating() -> None:
    """">=" let the laptop and the server resolve different releases - notably
    Playwright, which bundles its own Chromium."""
    lines = [
        ln.strip()
        for ln in Path("requirements.txt").read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    assert lines, "requirements.txt is empty"
    floating = [ln for ln in lines if "==" not in ln]
    assert not floating, f"these are not pinned: {floating}"
    assert any(ln.startswith("playwright==") for ln in lines)


def test_docker_pins_the_python_patch_release() -> None:
    dockerfile = Path("Dockerfile").read_text(encoding="utf-8")
    base = re.search(r"^FROM (python:[^\s]+)", dockerfile, re.M).group(1)
    assert re.match(r"python:3\.\d+\.\d+-", base), f"{base} floats between builds"


def test_erp_timeouts_can_be_raised_without_a_code_change(monkeypatch, tmp_path) -> None:
    """A server reaching iERP over the internet needs longer waits than a laptop."""
    from config import load_config

    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.delenv("ERP_NAVIGATION_TIMEOUT_MS", raising=False)
    default = load_config().erp.navigation_timeout_ms

    monkeypatch.setenv("ERP_NAVIGATION_TIMEOUT_MS", "120000")
    monkeypatch.setenv("ERP_DOWNLOAD_TIMEOUT_MS", "90000")
    raised = load_config().erp
    assert raised.navigation_timeout_ms == 120000 != default
    assert raised.download_timeout_ms == 90000


def test_render_blueprint_raises_the_timeouts_in_production() -> None:
    import yaml

    env = {e["key"]: e.get("value") for e in yaml.safe_load(Path("render.yaml").read_text())["services"][0]["envVars"]}
    assert int(env["ERP_NAVIGATION_TIMEOUT_MS"]) >= 90000
    assert int(env["ERP_DOWNLOAD_TIMEOUT_MS"]) >= 90000


def test_health_reports_what_the_box_is_running(monkeypatch, tmp_path) -> None:
    """So the two machines can be compared instead of guessed about."""
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    report = server.environment_report()
    assert report["playwright"] not in ("", "missing")
    assert report["python"].startswith("3.")
    assert report["erp_navigation_timeout_ms"] > 0
    assert "erp_base_url" in report and "gemini_model" in report


def test_pinned_playwright_matches_the_installed_one() -> None:
    """The image installs Chromium for whatever Playwright pip resolved, so the
    pin is what actually decides the browser version in production."""
    from importlib.metadata import version

    pinned = re.search(r"^playwright==([\d.]+)", Path("requirements.txt").read_text(encoding="utf-8"), re.M).group(1)
    assert version("playwright") == pinned


# ------------------------------------- the real thing, against a fake iERP

sync_api = pytest.importorskip("playwright.sync_api")

FORM = """<html><head><title>Desire | Sign In</title></head><body>
<form method="post" action="/allinone/Login.aspx">
  <input type="text" id="txtUserName" name="txtUserName" placeholder="User Name">
  <input type="password" id="txtPassword" name="txtPassword" placeholder="Password">
  <select id="ddlCompany" name="ddlCompany"><option selected>DESIRE ENERGY SOLUTIONS PVT LTD</option></select>
  <select id="ddlYear" name="ddlYear"><option selected>2026-27</option></select>
  <input type="submit" id="cmdSubmit" name="cmdSubmit" value="Sign in">
</form></body></html>"""

SLOW_POST_SECONDS = 2.0


@pytest.fixture()
def slow_ierp():
    """A fake iERP on localhost that takes its time answering the Sign In post.

    A real server (rather than Playwright routing) because a sync route handler
    runs on the client's own thread: sleeping in one stalls the very waits under
    test and proves nothing.
    """
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, body: str):
            raw = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path.startswith("/allinone/Dashboard"):
                return self._send('<a href="/DesireIERP/General/Default.aspx">Finance</a>')
            if self.path.startswith("/DesireIERP/General/Default.aspx"):
                return self._send("<div>Finance home</div>")
            return self._send(FORM)

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            time.sleep(SLOW_POST_SECONDS)  # iERP thinking, as seen from a cloud server
            self._send("<script>location.href='/allinone/Dashboard/Dashboard.aspx?CompanyId=1'</script>")

    server_ = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server_.serve_forever, daemon=True).start()
    host = f"http://127.0.0.1:{server_.server_address[1]}"
    yield host
    server_.shutdown()


def test_login_survives_a_slow_postback_like_the_server_sees(slow_ierp, tmp_path: Path, monkeypatch) -> None:
    """The exact production shape: the Sign In click gives up waiting for the
    postback, but the login is going through. Before the fix this ended the run
    with a bare "Timeout 45000ms exceeded ... waiting for scheduled navigations".
    """
    from config import load_config
    from erp.login import login_to_erp

    try:
        pw = sync_api.sync_playwright().start()
        browser = pw.chromium.launch(headless=True)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Chromium not available: {exc}")

    context = browser.new_context()
    page = context.new_page()
    try:
        monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
        monkeypatch.setenv("ERP_USERNAME", "2154")
        monkeypatch.setenv("ERP_PASSWORD", "s3cret")
        cfg = load_config()
        # Half the time the server needs: the click must not be what decides.
        nav_timeout = int(SLOW_POST_SECONDS * 1000 / 2)
        context.set_default_timeout(nav_timeout)
        erp = dataclasses.replace(
            cfg.erp,
            base_url=slow_ierp,
            login_url=f"{slow_ierp}/allinone/Login.aspx",
            finance_default_url=f"{slow_ierp}/DesireIERP/General/Default.aspx",
            navigation_timeout_ms=nav_timeout,
        )
        login_to_erp(page, dataclasses.replace(cfg, erp=erp))
        assert "Default.aspx" in page.url, page.url
    finally:
        browser.close()
        pw.stop()


# ------------------------------------------------- the collapsed submenu


def test_navigation_waits_for_the_submenu_instead_of_pausing() -> None:
    """A fixed pause after expanding the sidebar is a guess: too short on a
    loaded server, where the Edit link stays hidden and the click then burns
    its whole timeout on an element that can never be clicked."""
    for path, selector in (("erp/fetch_vouchers.py", "CashPayVouchers.aspx"),
                           ("erp/fetch_tour_vouchers.py", "LIST_PAGE")):
        src = Path(path).read_text(encoding="utf-8")
        nav = src[src.index("def navigate_to_"):src.index("def _set_", src.index("def navigate_to_"))]
        assert "wait_visible" in nav, f"{path} does not wait for the submenu"
        assert "wait_for_timeout(600)" not in nav, f"{path} still pauses blindly"


def test_wait_visible_reports_hidden_elements(monkeypatch) -> None:
    from erp.erp_client import wait_visible

    class Loc:
        def __init__(self, ok): self.ok = ok
        def wait_for(self, state=None, timeout=None):
            if not self.ok:
                raise TimeoutError("not visible")

    page_visible = SimpleNamespace(locator=lambda s: SimpleNamespace(first=Loc(True)))
    page_hidden = SimpleNamespace(locator=lambda s: SimpleNamespace(first=Loc(False)))
    assert wait_visible(page_visible, "a", 10) is True
    assert wait_visible(page_hidden, "a", 10) is False


# ---------------------------------------------------------------------------
# Surviving a small, slow host
#
# Render replaces an instance whose health check does not answer in five
# seconds. Every restart ends the run that was going and empties the in-memory
# queue, so what matters is that nothing the host polls can ever be slow.
# ---------------------------------------------------------------------------


def test_health_check_touches_nothing_slow(monkeypatch) -> None:
    """The health endpoint must not read config, package metadata or disk.

    Those are the things that get slow exactly when the host is struggling,
    which is when a wrong answer here costs the service a restart.
    """
    import api.server as server

    def explode(*_a, **_kw):  # pragma: no cover - the point is that it is not called
        raise AssertionError("the health check did real work")

    monkeypatch.setattr(server, "load_config", explode)
    monkeypatch.setattr(server, "environment_report", explode)

    with TestClient(server.create_app()) as c:
        body = c.get("/api/health").json()
    assert body["status"] == "ok"
    assert body["started_at"]


def test_health_check_answers_while_the_worker_is_busy(tmp_path, monkeypatch) -> None:
    """A run holds the single ERP worker for minutes. The health check shares a
    process with it, so prove it still answers rather than queueing behind it.
    """
    import api.auth as auth
    import api.server as server
    import api.users as users

    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("ERP_USERNAME", "u")
    monkeypatch.setenv("ERP_PASSWORD", "p")
    monkeypatch.setattr(users, "USERS_FILE", tmp_path / "users.json")
    monkeypatch.setattr(auth, "_SECRET_FILE", tmp_path / ".secret")
    monkeypatch.setattr(server, "_runs", {})
    monkeypatch.setattr(server, "_waiting", [])
    users.set_user("asha", "asha-pass-1", "Asha Verma")

    busy, release = threading.Event(), threading.Event()

    def slow_run(**_kw):
        busy.set()
        release.wait(timeout=30)
        return {"ok": True, "stats": {}, "report_path": "", "error": ""}

    monkeypatch.setattr(server, "run_verification", slow_run)
    try:
        with TestClient(server.create_app()) as c:
            token = c.post("/api/auth/login", json={"username": "asha", "password": "asha-pass-1"})
            c.headers.update({"Authorization": f"Bearer {token.json()['access_token']}"})
            c.post("/api/run", json={"from_date": "01-Dec-2026", "till_date": "02-Dec-2026"})
            assert busy.wait(timeout=10), "the run never started"

            started = time.perf_counter()
            res = c.get("/api/health")
            took = time.perf_counter() - started
        assert res.status_code == 200
        # Render's limit is 5s; anything near it means the check is sharing a
        # queue with the run.
        assert took < 1.0, f"health check took {took:.2f}s while a run was going"
    finally:
        release.set()


def test_a_forgotten_run_id_explains_the_restart() -> None:
    """After a restart the UI is still polling an id this process never had.
    "Not found" sends people looking for a bug in the id; the restart is the
    answer."""
    import api.server as server

    detail = server._lost_run_detail("abc123")
    assert "abc123" in detail
    assert "restart" in detail.lower() and "memory" in detail.lower()


def test_slow_mo_is_off_when_headless(monkeypatch) -> None:
    """slow_mo pauses before every browser action so a developer can watch one
    work. settings.json already keeps it at 0; this pins it to 0 on a headless
    host whatever that file later says, because nobody is watching a server."""
    from config import load_config

    monkeypatch.setenv("ERP_HEADLESS", "true")
    monkeypatch.delenv("ERP_SLOW_MO_MS", raising=False)
    assert load_config().erp.slow_mo_ms == 0

    # An explicit setting still wins, for debugging a headless run.
    monkeypatch.setenv("ERP_SLOW_MO_MS", "50")
    assert load_config().erp.slow_mo_ms == 50


def test_headless_runs_drop_fonts_and_video(monkeypatch) -> None:
    """Fonts and video are never read by the agent, so not fetching them is RAM
    and bandwidth saved on a small instance."""
    from config import load_config

    monkeypatch.setenv("ERP_HEADLESS", "true")
    monkeypatch.delenv("ERP_BLOCK_HEAVY_RESOURCES", raising=False)
    assert load_config().erp.block_heavy_resources is True

    monkeypatch.setenv("ERP_BLOCK_HEAVY_RESOURCES", "false")
    assert load_config().erp.block_heavy_resources is False


def test_the_resource_filter_keeps_documents_and_drops_images() -> None:
    """A download is a document navigation. If the filter ever aborted those,
    every supporting document would go missing."""
    from erp.erp_client import BLOCKED_RESOURCE_TYPES, _block_heavy_resources

    handler = {}

    class FakeContext:
        def route(self, _pattern, fn):
            handler["fn"] = fn

    _block_heavy_resources(FakeContext())

    class FakeRoute:
        def __init__(self, kind):
            self.request = SimpleNamespace(resource_type=kind)
            self.action = ""

        def abort(self):
            self.action = "abort"

        def continue_(self):
            self.action = "continue"

    # "image" belongs in this list, not the blocked one: iERP's attach-document
    # control is an <img>, and an aborted image collapses to zero size, so
    # Playwright no longer sees it as visible and supporting documents cannot
    # be downloaded. A live run failed exactly that way on 09-Dec-2026.
    for kind in ("document", "image", "xhr", "script", "stylesheet", "fetch"):
        route = FakeRoute(kind)
        handler["fn"](route)
        assert route.action == "continue", f"{kind} must still load"

    for kind in BLOCKED_RESOURCE_TYPES:
        route = FakeRoute(kind)
        handler["fn"](route)
        assert route.action == "abort", f"{kind} should not be fetched"


# ---------------------------------------------------------------------------
# Fitting a long run into a small instance
#
# Measured on a 15-voucher run: Chromium grows 10-12 MB per voucher, and the
# whole process peaked at 725 MB. The free instance has 512 MB, which is why a
# 93-voucher run was killed at voucher 17.
# ---------------------------------------------------------------------------


def test_pandas_is_not_loaded_by_a_live_run() -> None:
    """pandas costs ~50 MB resident and is only needed to read an offline Excel
    export, which a live iERP run never does. Importing the server must not
    drag it in."""
    import subprocess
    import sys

    code = (
        "import sys; import api.server; "
        "sys.exit(1 if 'pandas' in sys.modules else 0)"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=str(Path(__file__).resolve().parents[1]))
    assert result.returncode == 0, "importing api.server pulled pandas in"


def test_the_offline_export_still_reads_excel(tmp_path) -> None:
    """Making pandas lazy must not quietly break the path that needs it."""
    pytest.importorskip("pandas")
    import pandas as pd

    from modules.data_processor import load_erp_export_rows

    export = tmp_path / "export.xlsx"
    pd.DataFrame([{"No": "GPV/1/26-27", "Amount": "1,200.00"}]).to_excel(export, index=False)
    rows = load_erp_export_rows(export)
    assert [r.voucher_no for r in rows] == ["GPV/1/26-27"]


def test_nan_amounts_are_zero_without_pandas() -> None:
    """_safe_float used pandas' isna(); it now tests NaN directly. Same answers."""
    from modules.data_processor import _safe_float

    assert _safe_float(float("nan")) == 0.0
    assert _safe_float(None) == 0.0
    assert _safe_float("1,200.50") == 1200.50
    assert _safe_float(7) == 7.0


class _FakeChecker:
    def __init__(self):
        self.submitted = []

    def submit(self, label, lines, atts, err):
        self.submitted.append(label)


def _batch(monkeypatch, summaries, start, count):
    """Run _download_batch over fake vouchers, with iERP stubbed out."""
    import main

    monkeypatch.setattr(
        main, "fetch_voucher_detail_isolated",
        lambda page, cfg, summary, inspect_dom=False: (summary, ""),
    )
    monkeypatch.setattr(main, "download_voucher_attachments", lambda page, cfg, voucher: [])
    monkeypatch.setattr(main, "normalize_voucher_record", lambda voucher: [voucher])

    checker = _FakeChecker()
    reached = main._download_batch(
        object(), SimpleNamespace(), "cash", SimpleNamespace(tada=None), checker,
        {"attachments_downloaded": 0}, lambda _m: None,
        summaries=summaries, start=start, count=count, inspect_dom=False,
    )
    return reached, checker.submitted


def test_a_batch_covers_exactly_its_slice(monkeypatch) -> None:
    summaries = [SimpleNamespace(voucher_no=f"V{i}", voucher_id=str(i)) for i in range(1, 8)]

    reached, done = _batch(monkeypatch, summaries, start=0, count=3)
    assert reached == 3
    assert [d.split()[-1] for d in done] == ["V1", "V2", "V3"]

    reached, done = _batch(monkeypatch, summaries, start=3, count=3)
    assert reached == 6
    assert [d.split()[-1] for d in done] == ["V4", "V5", "V6"]

    # The last, short batch stops at the end rather than running off it.
    reached, done = _batch(monkeypatch, summaries, start=6, count=3)
    assert reached == 7
    assert [d.split()[-1] for d in done] == ["V7"]


def test_batches_number_vouchers_against_the_whole_run(monkeypatch) -> None:
    """A voucher in the third batch is still "23 of 93", not "3 of 10" - the
    progress log must not restart its count when the browser does."""
    summaries = [SimpleNamespace(voucher_no=f"V{i}", voucher_id=str(i)) for i in range(1, 11)]
    _reached, done = _batch(monkeypatch, summaries, start=6, count=2)
    assert done[0].startswith("Check [7/10]")
    assert done[1].startswith("Check [8/10]")


def test_batch_size_zero_means_one_browser_for_everything(monkeypatch) -> None:
    """A laptop with memory to spare should not pay for extra logins."""
    summaries = [SimpleNamespace(voucher_no=f"V{i}", voucher_id=str(i)) for i in range(1, 31)]
    reached, done = _batch(monkeypatch, summaries, start=0, count=0)
    assert reached == 30 and len(done) == 30


def test_recycling_is_off_by_default_and_on_for_render(monkeypatch) -> None:
    from config import load_config

    monkeypatch.delenv("ERP_RESTART_BROWSER_EVERY", raising=False)
    assert load_config().erp.restart_browser_every == 0

    monkeypatch.setenv("ERP_RESTART_BROWSER_EVERY", "10")
    assert load_config().erp.restart_browser_every == 10

    render = (Path(__file__).resolve().parents[1] / "render.yaml").read_text(encoding="utf-8")
    assert "ERP_RESTART_BROWSER_EVERY" in render, "the deployed service must recycle the browser"


def test_the_ui_is_told_whether_anything_survives_a_restart(tmp_path, monkeypatch) -> None:
    """A SQLite file is only as durable as the filesystem under it. On a
    container with no mounted disk the database is gone after every restart, so
    the UI must not tell people their checked vouchers are still there."""
    import api.auth as auth
    import api.server as server
    import api.users as users

    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(users, "USERS_FILE", tmp_path / "users.json")
    monkeypatch.setattr(auth, "_SECRET_FILE", tmp_path / ".secret")
    users.set_user("asha", "asha-pass-1", "Asha Verma")

    def config_says(**env):
        for k, v in env.items():
            if v is None:
                monkeypatch.delenv(k, raising=False)
            else:
                monkeypatch.setenv(k, v)
        with TestClient(server.create_app()) as c:
            token = c.post("/api/auth/login", json={"username": "asha", "password": "asha-pass-1"})
            c.headers.update({"Authorization": f"Bearer {token.json()['access_token']}"})
            return c.get("/api/config").json()

    # Plain SQLite on a container filesystem: nothing survives.
    assert config_says(DATABASE_URL=None, STORAGE_IS_PERSISTENT=None)["persistent_storage"] is False

    # An external database does survive, and is the free way to fix it.
    assert config_says(DATABASE_URL="postgresql+psycopg://u:p@host/db")["persistent_storage"] is True

    # Or say so explicitly, for a SQLite file on a real mounted disk.
    assert config_says(DATABASE_URL=None, STORAGE_IS_PERSISTENT="true")["persistent_storage"] is True


def test_the_postgres_driver_is_installed() -> None:
    """config.py has always rewritten a postgres:// URL into a psycopg one. Without
    the driver in requirements that failed at the first query, so the only way a
    disk-less host can keep checked vouchers was unusable."""
    reqs = (Path(__file__).resolve().parents[1] / "requirements.txt").read_text(encoding="utf-8")
    assert "psycopg" in reqs
    __import__("psycopg")


# ---------------------------------------------------------------------------
# Stopping instead of being killed
# ---------------------------------------------------------------------------


def _cgroup(tmp_path, used_mb, limit_mb):
    """A fake cgroup v2 directory reporting this usage against this limit."""
    (tmp_path / "memory.current").write_text(str(used_mb * 1048576), encoding="utf-8")
    (tmp_path / "memory.max").write_text(str(limit_mb * 1048576), encoding="utf-8")
    return tmp_path


def test_memory_reading_comes_from_the_limit_the_host_enforces(tmp_path, monkeypatch) -> None:
    from modules import memory_guard

    cg = _cgroup(tmp_path, used_mb=384, limit_mb=512)
    monkeypatch.setattr(memory_guard, "_V2_USAGE", cg / "memory.current")
    monkeypatch.setattr(memory_guard, "_V2_LIMIT", cg / "memory.max")

    assert memory_guard.usage_fraction() == pytest.approx(0.75)
    assert "384 MB of 512 MB (75%)" == memory_guard.describe()


def test_no_limit_means_the_guard_does_nothing(tmp_path, monkeypatch) -> None:
    """On a laptop there is no cgroup limit, and nothing is going to kill the
    run, so the guard must stay out of the way entirely."""
    from modules import memory_guard
    from modules.memory_guard import MemoryGuard

    missing = tmp_path / "nope"
    for name in ("_V2_USAGE", "_V2_LIMIT", "_V1_USAGE", "_V1_LIMIT"):
        monkeypatch.setattr(memory_guard, name, missing)

    assert memory_guard.usage_fraction() is None
    guard = MemoryGuard(0.85)
    assert guard.enabled is False
    assert guard.should_stop() is False


def test_unlimited_cgroup_is_treated_as_no_limit(tmp_path, monkeypatch) -> None:
    """cgroup v2 writes the word "max" when there is no cap; reading that as a
    number would make the guard think the container was always empty."""
    from modules import memory_guard

    (tmp_path / "memory.current").write_text("12345", encoding="utf-8")
    (tmp_path / "memory.max").write_text("max", encoding="utf-8")
    monkeypatch.setattr(memory_guard, "_V2_USAGE", tmp_path / "memory.current")
    monkeypatch.setattr(memory_guard, "_V2_LIMIT", tmp_path / "memory.max")

    assert memory_guard.read_usage() is None


def test_guard_trips_only_once_the_threshold_is_crossed(tmp_path, monkeypatch) -> None:
    from modules import memory_guard
    from modules.memory_guard import MemoryGuard

    cg = _cgroup(tmp_path, used_mb=400, limit_mb=512)  # 78%
    monkeypatch.setattr(memory_guard, "_V2_USAGE", cg / "memory.current")
    monkeypatch.setattr(memory_guard, "_V2_LIMIT", cg / "memory.max")

    guard = MemoryGuard(0.85)
    assert guard.enabled is True
    assert guard.should_stop() is False

    (cg / "memory.current").write_text(str(450 * 1048576), encoding="utf-8")  # 88%
    assert guard.should_stop() is True
    assert "88%" in guard.reason()
    assert "report" in guard.reason().lower()


def test_a_full_container_stops_the_batch_and_says_where_it_got_to(monkeypatch) -> None:
    """The point of the guard: a run that would have been killed at voucher 4
    instead ends at voucher 3, with those three checked and reportable."""
    import main

    summaries = [SimpleNamespace(voucher_no=f"V{i}", voucher_id=str(i)) for i in range(1, 11)]
    monkeypatch.setattr(
        main, "fetch_voucher_detail_isolated",
        lambda page, cfg, summary, inspect_dom=False: (summary, ""),
    )
    monkeypatch.setattr(main, "download_voucher_attachments", lambda page, cfg, voucher: [])
    monkeypatch.setattr(main, "normalize_voucher_record", lambda voucher: [voucher])
    monkeypatch.setattr(main.memory_guard, "describe", lambda: "440 MB of 512 MB (86%)")

    class FullAfterThree:
        """Fine for three vouchers, then over the line."""
        enabled = True
        stopped_at_fraction = 0.86

        def __init__(self):
            self.checks = 0

        def should_stop(self):
            self.checks += 1
            return self.checks > 3

        def reason(self):
            return "Stopped early:"

    checker = _FakeChecker()
    result = main._download_batch(
        object(), SimpleNamespace(), "cash", SimpleNamespace(tada=None), checker,
        {"attachments_downloaded": 0}, lambda _m: None,
        summaries=summaries, start=0, count=0, inspect_dom=False, guard=FullAfterThree(),
    )

    reached, stopped = main._unpack_batch_result(result)
    assert stopped is True
    assert reached == 3, "the vouchers before the stop must still count as done"
    assert len(checker.submitted) == 3, "every downloaded voucher is still queued for checking"


def test_a_finished_batch_is_not_reported_as_stopped(monkeypatch) -> None:
    """The negative-number signal must not be confused with a normal finish."""
    import main

    assert main._unpack_batch_result(10) == (10, False)
    assert main._unpack_batch_result(0) == (0, False)
    assert main._unpack_batch_result(-1) == (0, True)
    assert main._unpack_batch_result(-4) == (3, True)


def test_a_dom_dump_that_fails_does_not_replace_the_real_error(tmp_path) -> None:
    """The DOM dump exists to explain a failure. It runs JavaScript in the page,
    and after a rejected Sign In iERP is often mid-navigation, so that read can
    fail - which used to surface "Execution context was destroyed" in place of
    "iERP rejected the login". The explanation must never become the error.
    """
    from erp.erp_client import capture_dom_inventory

    class NavigatingPage:
        def evaluate(self, _script):
            raise RuntimeError("Execution context was destroyed, most likely because of a navigation")

    result = capture_dom_inventory(NavigatingPage(), "login_rejected", tmp_path)
    assert "no DOM dump" in str(result)
    assert "navigating" in str(result)


def test_a_working_dom_dump_is_still_written(tmp_path) -> None:
    from erp.erp_client import capture_dom_inventory

    class GoodPage:
        def evaluate(self, _script):
            return {"url": "https://ierp/login.aspx", "title": "Login", "element_count": 2, "elements": []}

    out = capture_dom_inventory(GoodPage(), "login_rejected", tmp_path)
    assert out.exists()
    assert "login.aspx" in out.read_text(encoding="utf-8")


# --------------------------------------------------- stopping a run on demand


def test_a_cancel_beats_the_memory_guard_in_the_reason_given() -> None:
    """Both can be true at once - a long run near the limit that the user then
    stops. What they asked for is what the run should report."""
    from modules.memory_guard import RunStopper

    class AlwaysFull:
        enabled = True

        def should_stop(self):
            return True

        def reason(self):
            return "Memory is nearly full"

    stopper = RunStopper(AlwaysFull(), lambda: True)
    assert stopper.should_stop() is True
    assert stopper.stopped_by == "cancel"
    assert stopper.reason() == "Stopped at your request."


def test_the_memory_guard_still_speaks_when_nobody_cancelled() -> None:
    from modules.memory_guard import RunStopper

    class AlwaysFull:
        enabled = True

        def should_stop(self):
            return True

        def reason(self):
            return "Memory is nearly full"

    stopper = RunStopper(AlwaysFull(), lambda: False)
    assert stopper.should_stop() is True
    assert stopper.stopped_by == "memory"
    assert "Memory" in stopper.reason()


def test_a_broken_cancel_callback_does_not_kill_the_run() -> None:
    """The callback comes from the web layer. If it ever raises, the run must
    carry on rather than die for a reason that has nothing to do with iERP."""
    from modules.memory_guard import RunStopper

    def explode():
        raise RuntimeError("the web layer went away")

    assert RunStopper(None, explode).should_stop() is False


def test_a_cancelled_batch_stops_between_vouchers(monkeypatch) -> None:
    """Stopping mid-voucher would leave a half-downloaded voucher to be checked,
    so the request is only honoured at the top of the loop."""
    import main
    from modules.memory_guard import RunStopper

    import main as _m

    monkeypatch.setattr(_m, "fetch_voucher_detail_isolated",
                        lambda page, cfg, summary, inspect_dom=False: (summary, ""))
    monkeypatch.setattr(_m, "download_voucher_attachments", lambda page, cfg, voucher: [])
    monkeypatch.setattr(_m, "normalize_voucher_record", lambda voucher: [voucher])

    summaries = [SimpleNamespace(voucher_no=f"V{i}", voucher_id=str(i)) for i in range(1, 11)]
    checker = _FakeChecker()
    stop_after = {"n": 0}

    def cancelled() -> bool:
        stop_after["n"] += 1
        return stop_after["n"] > 2

    result = main._download_batch(
        object(), SimpleNamespace(), "cash", SimpleNamespace(tada=None), checker,
        {"attachments_downloaded": 0}, lambda _m: None,
        summaries=summaries, start=0, count=0, inspect_dom=False,
        guard=RunStopper(None, cancelled),
    )
    reached, stopped = main._unpack_batch_result(result)
    assert stopped is True
    assert reached == 2
    assert len(checker.submitted) == 2, "no voucher may be left half-downloaded"


def test_discarding_a_run_removes_only_its_own_lines(tmp_path) -> None:
    """A cancelled run must not leave rows behind, or the next run skips every
    voucher it had already reached - the opposite of starting again."""
    from database.database import VoucherDatabase

    db = VoucherDatabase(f"sqlite:///{tmp_path / 'v.db'}")
    db.start_run("keep-me")
    db.start_run("cancel-me")

    def store(run_id: str, voucher_id: str) -> None:
        db.save_line_item_result(run_id, "new", {
            "voucher_id": voucher_id, "line_no": 1, "voucher_no": voucher_id,
            "source_hash": "h", "attachment_hashes": [], "policy_version": "v1",
            "final_decision": "APPROVE", "processing_status": "completed",
        })

    store("keep-me", "V1")
    store("cancel-me", "V2")
    store("cancel-me", "V3")

    assert db.discard_run("cancel-me") == 2
    assert db.needs_processing("V2", 1, "h", [], "v1")[0] is True, "a discarded line is checked again"
    assert db.needs_processing("V1", 1, "h", [], "v1")[0] is False, "another run's work is untouched"
    assert db.discard_run("cancel-me") == 0, "discarding twice is harmless"


# ------------------------------------------------ Stop kills the browser now


def test_only_browser_processes_of_this_process_are_killed(monkeypatch) -> None:
    """Stop must not reach anything but the run's own browser. A stray match on
    some other program the machine is running would be a serious bug."""
    import psutil

    from modules import run_killer

    order: list[int] = []

    class FakeProc:
        def __init__(self, pid, name):
            self.pid, self._name = pid, name

        def name(self):
            return self._name

        def terminate(self):
            order.append(self.pid)

    kids = [FakeProc(11, "node.exe"), FakeProc(12, "chrome.exe"),
            FakeProc(13, "python.exe"), FakeProc(14, "Code.exe")]

    monkeypatch.setattr(psutil, "Process", lambda: SimpleNamespace(children=lambda recursive: kids))
    monkeypatch.setattr(psutil, "wait_procs", lambda procs, timeout: (procs, []))

    assert run_killer.kill_browser() == 2
    # Chromium before the driver that owns it: the other way round can leave it
    # orphaned, still holding the memory the kill was meant to free.
    assert order == [12, 11], "browsers only, innermost first"


def test_a_process_that_exits_while_being_listed_is_skipped(monkeypatch) -> None:
    """Chromium shuts itself down all the time. Looking at one that has just
    gone must not take the whole stop down with it."""
    import psutil

    from modules import run_killer

    class Vanished:
        pid = 9

        def name(self):
            raise psutil.NoSuchProcess(9)

    monkeypatch.setattr(psutil, "Process", lambda: SimpleNamespace(children=lambda recursive: [Vanished()]))
    assert run_killer.browser_processes() == []


def test_killing_when_nothing_is_running_is_harmless(monkeypatch) -> None:
    import psutil

    from modules import run_killer

    monkeypatch.setattr(psutil, "Process", lambda: SimpleNamespace(children=lambda recursive: []))
    assert run_killer.kill_browser() == 0


def test_a_killed_browser_is_reported_as_cancelled_not_failed(monkeypatch, tmp_path) -> None:
    """Stop kills the browser, so Playwright raises. That exception is the run
    ending as asked - reporting it as a failure would send the user hunting for
    an iERP problem that does not exist."""
    import main

    class Killed(Exception):
        pass

    def explode(*_a, **_k):
        raise Killed("Target page, context or browser has been closed")

    monkeypatch.setattr(main, "erp_browser_session", explode)
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))

    result = main.run_verification(
        from_date="01-Dec-2026", till_date="01-Dec-2026",
        progress=lambda _m: None, cancelled=lambda: True,
    )
    assert result["cancelled"] is True
    assert result["ok"] is True
    assert result["report_path"] == "", "a cancelled run must not leave a report"
    assert "Stopped at your request" in result["notice"]


def test_the_same_crash_without_a_stop_is_still_a_failure(monkeypatch, tmp_path) -> None:
    """The cancelled flag is what tells the two apart, so a genuine browser
    crash must still surface."""
    import main

    def explode(*_a, **_k):
        raise RuntimeError("Target page, context or browser has been closed")

    monkeypatch.setattr(main, "erp_browser_session", explode)
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))

    with pytest.raises(RuntimeError):
        main.run_verification(from_date="01-Dec-2026", till_date="01-Dec-2026",
                              progress=lambda _m: None, cancelled=lambda: False)
