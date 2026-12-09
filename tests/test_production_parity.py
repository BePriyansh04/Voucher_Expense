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
from pathlib import Path
from types import SimpleNamespace

import pytest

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
