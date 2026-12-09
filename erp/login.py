"""Desire iERP authentication and Finance module navigation."""

from __future__ import annotations

import logging
import time
from typing import Any

from config import AppConfig
from erp.erp_client import (
    ERPLoginError,
    capture_dom_inventory,
    click_and_navigate,
    click_postback,
    describe_page,
    find_first_visible_locator,
)

logger = logging.getLogger(__name__)


_USER_SELECTORS = [
    "input#txtUserName",
    "input[placeholder*='User Name' i]",
    "input[placeholder*='Username' i]",
    "input[name*='user' i]",
    "input[id*='user' i]",
]
_PASSWORD_SELECTORS = [
    "input#txtPassword",
    "input[placeholder*='Password' i]",
    "input[type='password']",
]
_COMPANY_SELECTORS = [
    "select#ddlCompany",
    "select[name*='Company' i]",
    "select[id*='Company' i]",
    "input[name*='Company' i]",
]
_YEAR_SELECTORS = [
    "select#ddlYear",
    "select[name*='Year' i]",
    "select[id*='Year' i]",
    "input[name*='Year' i]",
]
_SIGN_IN_SELECTORS = [
    "input#cmdSubmit",
    "button:has-text('Sign In')",
    "input[type='submit'][value*='Sign In' i]",
    "input[type='button'][value*='Sign In' i]",
    "a:has-text('Sign In')",
]


def _settle(page: Any) -> None:
    """Wait for any page load / ASP.NET postback in flight to finish."""
    for state in ("domcontentloaded", "load", "networkidle"):
        try:
            page.wait_for_load_state(state, timeout=15000)
        except Exception:  # noqa: BLE001 - best effort; the next step reports real failures
            return


def _field_value(page: Any, candidates: list[str]) -> str:
    loc = find_first_visible_locator(page, candidates, timeout_ms=1500)
    if loc is None:
        return ""
    try:
        return loc.input_value() or ""
    except Exception:  # noqa: BLE001
        return ""


def _login_error_text(page: Any) -> str:
    """The message iERP shows on a rejected login, e.g. 'Login Error: Missing Password'."""
    for sel in ("text=/Login Error[^<]*/i", "#hfErrorMessage"):
        try:
            loc = page.locator(sel).first
            text = (loc.input_value() if sel.startswith("#") else loc.inner_text(timeout=1500)).strip()
            if text:
                return " ".join(text.split())[:200]
        except Exception:  # noqa: BLE001
            continue
    return ""


def _norm(text: str) -> str:
    return " ".join((text or "").replace(".", " ").split()).upper()


def _choose_option(page: Any, candidates: list[str], wanted: str, field_label: str, cfg: AppConfig) -> None:
    """Pick `wanted` in a dropdown, waiting for iERP to load the options first.

    Matches option text or value ignoring case, dots and extra spaces. Gives up
    after 20 s with the options actually on offer, instead of Playwright's two
    silent 45 s timeouts.
    """
    locator = find_first_visible_locator(page, candidates, timeout_ms=5000)
    if locator is None:
        dump = capture_dom_inventory(page, f"login_{field_label.lower()}_missing", cfg.paths.logs_dir)
        raise ERPLoginError(f"Could not find the {field_label} dropdown on Login.aspx. Inspect {dump}.")

    tag = _tag_name(locator)
    if not tag:
        raise ERPLoginError(
            f"The {field_label} field could not be read: Login.aspx navigated while it was being "
            f"filled. The browser is on {describe_page(page)}."
        )
    if tag != "select":
        locator.fill(wanted)
        return

    target = _norm(wanted)
    options: list[dict[str, str]] = []
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            options = locator.evaluate(
                "el => Array.from(el.options).map(o => ({value: o.value, text: o.text.trim()}))"
            )
        except Exception:  # noqa: BLE001 - a postback is reloading the list; look again
            page.wait_for_timeout(500)
            continue
        # Exact text first, so "PVT LTD" never lands on a "PVT. LTD." sibling.
        match = next((o for o in options if o["text"] == wanted.strip()), None) or next(
            (o for o in options if target in (_norm(o["text"]), _norm(o["value"]))),
            None,
        )
        if match:
            locator.select_option(value=match["value"], timeout=10000)
            logger.info("Selected %s: %s", field_label, match["text"])
            return
        page.wait_for_timeout(500)

    on_offer = ", ".join(o["text"] for o in options if o["text"]) or "(the list is empty)"
    dump = capture_dom_inventory(page, f"login_{field_label.lower()}_not_found", cfg.paths.logs_dir)
    raise ERPLoginError(
        f"{field_label} '{wanted}' is not in iERP's {field_label} list. On offer: {on_offer}. "
        f"Check ERP_{field_label.upper()} in .env. Inspect {dump}."
    )


def _tag_name(locator: Any) -> str:
    """The element's tag, or "" if the page moved under us.

    Reading a tag runs JavaScript in the page. If iERP happens to be navigating
    at that moment - which it does after a Sign In postback, and far more often
    on a slow link than on an office LAN - Chromium destroys the execution
    context and the call raises. That is a page that moved, not a broken login,
    so the caller gets "" and decides what to do.
    """
    try:
        return str(locator.evaluate("el => el.tagName.toLowerCase()") or "")
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not read the element's tag (%s); the page is probably navigating.", type(exc).__name__)
        return ""


def _fill_text_or_select(page: Any, candidates: list[str], value: str, field_label: str) -> bool:
    """Fill a text input or select an option if the control is a <select>.

    Returns False if the field could not be filled, including when the page
    navigated mid-fill. Callers re-check the field's value afterwards, so a
    False here becomes another attempt rather than a crash.
    """
    if not value:
        return False

    locator = find_first_visible_locator(page, candidates, timeout_ms=2500)
    if locator is None:
        return False

    tag_name = _tag_name(locator)
    if not tag_name:
        return False

    try:
        if tag_name == "select":
            try:
                locator.select_option(label=value)
            except Exception:  # noqa: BLE001 - some builds label options by value
                locator.select_option(value=value)
            logger.debug("Selected %s option", field_label)
            return True

        locator.click()
        locator.fill(value)
    except Exception as exc:  # noqa: BLE001 - the page moved; the caller re-checks
        logger.debug("Could not fill %s (%s); the page is probably navigating.", field_label, type(exc).__name__)
        return False
    logger.debug("Filled %s input", field_label)
    return True


def _left_login_page(page: Any, timeout_ms: int) -> bool:
    """Did the Sign In postback actually take us off Login.aspx?

    iERP answers the post with a page that *then* redirects by script, so the
    move happens in two steps and a single look at the URL can land between
    them - reporting a failed login while the user is being signed in. So poll
    until the page has moved or the budget runs out.

    It returns as soon as either is true, so a generous budget costs nothing on
    a healthy login; a genuine rejection (iERP prints "Login Error: ...") is
    reported at once rather than waited out.

    Nothing here may raise: a settle that never goes quiet is not a failed login.
    """
    deadline = time.monotonic() + max(timeout_ms, 1000) / 1000
    while True:
        try:
            if "login.aspx" not in page.url.lower():
                return True
            if _login_error_text(page):
                return False
        except Exception:  # noqa: BLE001 - mid-navigation; look again
            pass
        if time.monotonic() >= deadline:
            break
        try:
            page.wait_for_timeout(250)
        except Exception:  # noqa: BLE001
            break
    try:
        return "login.aspx" not in page.url.lower()
    except Exception:  # noqa: BLE001
        return False


def login_to_erp(
    page: Any,
    cfg: AppConfig,
    manual_login: bool = False,
    inspect_dom: bool = False,
) -> None:
    """Authenticate into Desire iERP and open the Finance module.

    Supports automated credential entry from .env as well as manual browser login
    when MFA or interactive verification is required.
    """
    logger.info("Opening Desire iERP login page: %s", cfg.erp.login_url)
    page.goto(cfg.erp.login_url, wait_until="domcontentloaded")
    # Let the page's own scripts finish before touching the form; filling at
    # bare DOMContentLoaded lets them reset fields we already typed into.
    _settle(page)

    if inspect_dom:
        capture_dom_inventory(page, "login_page", cfg.paths.logs_dir)

    if manual_login:
        logger.info("Manual login enabled. Complete sign-in in the open browser window.")
        page.wait_for_url("**/Dashboard/**", timeout=180000)
    else:
        if not cfg.erp.username or not cfg.erp.password:
            raise ERPLoginError(
                "ERP_USERNAME and ERP_PASSWORD must be set in .env (or pass --manual-login)."
            )

        # Order matters on Login.aspx:
        #   1. Username first: iERP fills the Company list only once it knows the
        #      user (the list is empty before that, so choosing a company fails).
        #   2. Company, then Year: either may post the page back.
        #   3. Password LAST: a postback empties a typed password, and iERP then
        #      answers "Login Error: Missing Password".
        user_filled = _fill_text_or_select(page, _USER_SELECTORS, cfg.erp.username, "Username")
        if user_filled:
            page.keyboard.press("Tab")  # fire change/blur so iERP loads this user's companies
            _settle(page)
        if cfg.erp.company:
            _choose_option(page, _COMPANY_SELECTORS, cfg.erp.company, "Company", cfg)
            _settle(page)
        if cfg.erp.year:
            _choose_option(page, _YEAR_SELECTORS, cfg.erp.year, "Year", cfg)
            _settle(page)
        if not _field_value(page, _USER_SELECTORS):  # a postback may have cleared it
            _fill_text_or_select(page, _USER_SELECTORS, cfg.erp.username, "Username")

        pass_filled = _fill_text_or_select(page, _PASSWORD_SELECTORS, cfg.erp.password, "Password")
        if not user_filled or not pass_filled:
            dump = capture_dom_inventory(page, "login_failure", cfg.paths.logs_dir)
            raise ERPLoginError(
                f"Could not locate username/password fields on Login.aspx. Inspect {dump}."
            )

        # iERP answers "Missing Password" if anything empties the box between
        # typing and submitting (a page script or late postback). Check just before
        # the click, and if iERP still reports a missing password, type it again
        # and submit once more. A wrong password is never retried.
        nav_timeout = cfg.erp.navigation_timeout_ms
        for submit_try in range(2):
            page.wait_for_timeout(400)  # let any late page script run first
            for attempt in range(3):
                if _field_value(page, _USER_SELECTORS) and _field_value(page, _PASSWORD_SELECTORS):
                    break
                logger.warning("Login fields were cleared by the page; re-entering (attempt %d).", attempt + 1)
                _settle(page)
                _fill_text_or_select(page, _USER_SELECTORS, cfg.erp.username, "Username")
                _fill_text_or_select(page, _PASSWORD_SELECTORS, cfg.erp.password, "Password")
                page.wait_for_timeout(400)

            sign_in = find_first_visible_locator(page, _SIGN_IN_SELECTORS, timeout_ms=3000)
            if sign_in is None:
                dump = capture_dom_inventory(page, "login_button_missing", cfg.paths.logs_dir)
                raise ERPLoginError(f"Could not locate Sign In button. Inspect {dump}.")

            click_postback(sign_in, "the Sign In button", timeout_ms=min(nav_timeout, 20000))
            if _left_login_page(page, nav_timeout):
                break
            said = _login_error_text(page)
            if submit_try == 0 and "missing password" in said.lower():
                logger.warning("iERP reported 'Missing Password'; re-entering and submitting once more.")
                _settle(page)
                _fill_text_or_select(page, _USER_SELECTORS, cfg.erp.username, "Username")
                _fill_text_or_select(page, _PASSWORD_SELECTORS, cfg.erp.password, "Password")
                nav_timeout = min(nav_timeout, 15000)
                continue
            dump = capture_dom_inventory(page, "login_rejected", cfg.paths.logs_dir)
            raise ERPLoginError(
                (f"iERP rejected the login: {said}. " if said else
                 f"Login did not leave Login.aspx; the browser is on {describe_page(page)}. ")
                + f"Verify ERP_USERNAME / ERP_PASSWORD / company / year, and that iERP is reachable "
                  f"from this server. Inspect {dump}."
            )

    logger.info("Login succeeded. Current URL: %s", page.url)

    if inspect_dom:
        capture_dom_inventory(page, "dashboard_page", cfg.paths.logs_dir)

    if "Dashboard.aspx" in page.url:
        finance_tile = find_first_visible_locator(
            page,
            [
                "a:has-text('Finance')",
                "div:has-text('Finance') >> xpath=ancestor-or-self::a[1]",
                "button:has-text('Finance')",
                "text=Finance",
            ],
            timeout_ms=5000,
        )
        if finance_tile is not None:
            click_and_navigate(page, finance_tile, "the Finance tile", cfg.erp.navigation_timeout_ms)
            if "Dashboard.aspx" in page.url:
                # The tile did not take us anywhere; the module URL always works.
                logger.warning("Finance tile did not navigate; opening %s directly.", cfg.erp.finance_default_url)
                page.goto(cfg.erp.finance_default_url, wait_until="networkidle")
            logger.info("Opened Finance module: %s", page.url)
        else:
            logger.warning(
                "Finance tile not clicked directly; navigating to %s",
                cfg.erp.finance_default_url,
            )
            page.goto(cfg.erp.finance_default_url, wait_until="networkidle")
