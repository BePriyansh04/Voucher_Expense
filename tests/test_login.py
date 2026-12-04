"""Login against a fake iERP Login.aspx served by Playwright routing (no network).

The fake page reproduces the two things that empty the password on the real one:
  * the company/year dropdowns post the page back on change (password inputs are
    never re-filled by ASP.NET after a postback);
  * a page script that resets the password field shortly after load.
Submitting with an empty password returns "Login Error: Missing Password", exactly
as live iERP did on 28-Nov-2026.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from urllib.parse import parse_qs

import pytest

from config import load_config
from erp.erp_client import ERPLoginError
from erp.login import login_to_erp

sync_api = pytest.importorskip("playwright.sync_api")

# A .invalid host can never resolve, so nothing here can ever reach real iERP.
HOST = "https://ierp.invalid"
LOGIN = f"{HOST}/allinone/Login.aspx"
DASH = f"{HOST}/allinone/Dashboard/Dashboard.aspx?CompanyId=1"
FINANCE = f"{HOST}/DesireIERP/General/Default.aspx"


def _form(user: str = "", company: str = "", year: str = "", error: str = "") -> str:
    def opts(values, chosen):
        return "".join(f"<option{' selected' if v == chosen else ''}>{v}</option>" for v in values)

    return f"""<html><head><title>Desire | Sign In</title></head><body>
<form method="post" action="Login.aspx">
  {'<span id="lblError">' + error + '</span>' if error else ''}
  <input type="text" id="txtUserName" name="txtUserName" placeholder="User Name" value="{user}" onchange="this.form.submit()">
  <input type="password" id="txtPassword" name="txtPassword" placeholder="Password">
  <select id="ddlCompany" name="ddlCompany" onchange="this.form.submit()">
    {opts(["DESIRE ENERGY SOLUTIONS PVT. LTD. UP", "DESIRE ENERGY SOLUTIONS PVT LTD"], company) if user else ""}
  </select>
  <select id="ddlYear" name="ddlYear" onchange="this.form.submit()">
    {opts(["2025-26", "2026-27"], year)}
  </select>
  <input type="submit" id="cmdSubmit" name="cmdSubmit" value="Sign in">
</form>
<script>
  // Late page script that resets the password box (the slow_mo=0 race).
  setTimeout(function () {{ document.getElementById('txtPassword').value = ''; }}, 250);
</script>
</body></html>"""


@pytest.fixture()
def browser_page():
    try:
        pw = sync_api.sync_playwright().start()
        browser = pw.chromium.launch(headless=True)
    except Exception as exc:  # noqa: BLE001 - no browser installed on this machine
        pytest.skip(f"Chromium not available: {exc}")
    page = browser.new_context().new_page()
    seen: dict[str, list] = {"posts": []}

    def handle(route, request):
        url = request.url
        if url.startswith(LOGIN):
            if request.method == "POST":
                form = {k: v[0] for k, v in parse_qs(request.post_data or "").items()}
                seen["posts"].append(form)
                if "cmdSubmit" in form:
                    if form.get("txtPassword"):
                        # Redirect by script: a faked 302 is followed OUTSIDE page.route.
                        return route.fulfill(status=200, content_type="text/html", body=f"<script>location.href={DASH!r}</script>")
                    return route.fulfill(
                        status=200, content_type="text/html",
                        body=_form(form.get("txtUserName", ""), form.get("ddlCompany", ""), form.get("ddlYear", ""), "Login Error: Missing Password"),
                    )
                # Postback (username or a dropdown changed): text inputs keep their value,
                # the password comes back empty, and companies appear once a user is known.
                return route.fulfill(
                    status=200, content_type="text/html",
                    body=_form(form.get("txtUserName", ""), form.get("ddlCompany", ""), form.get("ddlYear", "")),
                )
            return route.fulfill(status=200, content_type="text/html", body=_form())
        if url.startswith(DASH):
            return route.fulfill(status=200, content_type="text/html", body=f'<a href="{FINANCE}">Finance</a>')
        if url.startswith(FINANCE):
            return route.fulfill(status=200, content_type="text/html", body="<div>Finance home</div>")
        return route.abort()

    page.route("**/*", handle)
    yield page, seen
    browser.close()
    pw.stop()


def _cfg(tmp_path: Path, monkeypatch, password: str = "s3cret"):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("ERP_USERNAME", "2154")
    monkeypatch.setenv("ERP_PASSWORD", password)
    monkeypatch.setenv("ERP_COMPANY", "DESIRE ENERGY SOLUTIONS PVT LTD")
    monkeypatch.setenv("ERP_YEAR", "2026-27")
    cfg = load_config()
    erp = dataclasses.replace(cfg.erp, base_url=HOST, login_url=LOGIN, finance_default_url=FINANCE, navigation_timeout_ms=8000)
    return dataclasses.replace(cfg, erp=erp)


def test_login_survives_postbacks_and_late_field_reset(browser_page, tmp_path: Path, monkeypatch) -> None:
    page, seen = browser_page
    login_to_erp(page, _cfg(tmp_path, monkeypatch))

    assert page.url.startswith(FINANCE)
    submit = [p for p in seen["posts"] if "cmdSubmit" in p][-1]
    assert submit["txtUserName"] == "2154"
    assert submit["txtPassword"] == "s3cret"
    assert submit["ddlCompany"] == "DESIRE ENERGY SOLUTIONS PVT LTD"
    assert submit["ddlYear"] == "2026-27"


def test_rejected_login_reports_ierp_message(browser_page, tmp_path: Path, monkeypatch) -> None:
    page, _seen = browser_page
    cfg = _cfg(tmp_path, monkeypatch)
    # Force an empty password onto the wire by clearing it at the very last moment.
    page.add_init_script(
        "document.addEventListener('submit', e => { const p = document.getElementById('txtPassword');"
        " if (e.submitter && e.submitter.id === 'cmdSubmit') p.value = ''; }, true);"
    )
    with pytest.raises(ERPLoginError) as err:
        login_to_erp(page, cfg)
    assert "iERP rejected the login: Login Error: Missing Password" in str(err.value)


def test_unknown_company_fails_fast_listing_what_is_on_offer(browser_page, tmp_path: Path, monkeypatch) -> None:
    import time as _t

    page, _seen = browser_page
    cfg = _cfg(tmp_path, monkeypatch)
    cfg = dataclasses.replace(cfg, erp=dataclasses.replace(cfg.erp, company="DESIRE ENERGY SOLUTIONS PVT LTD - ISD"))
    t0 = _t.perf_counter()
    with pytest.raises(ERPLoginError) as err:
        login_to_erp(page, cfg)
    msg = str(err.value)
    assert "is not in iERP's Company list" in msg
    assert "DESIRE ENERGY SOLUTIONS PVT. LTD. UP" in msg
    assert _t.perf_counter() - t0 < 40  # not two silent 45 s timeouts