"""Playwright browser session manager and safe DOM utilities for Desire iERP."""

from __future__ import annotations

import json
import logging
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from config import AppConfig

logger = logging.getLogger(__name__)


class ERPError(RuntimeError):
    """Base exception for Desire iERP automation failures."""


class ERPLoginError(ERPError):
    """Raised when login or module navigation fails."""


class ERPNavigationError(ERPError):
    """Raised when an expected ERP page or control cannot be located."""


def _import_playwright() -> Any:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise ERPError(
            "Playwright is not installed. Run `pip install playwright` and "
            "`playwright install chromium` first."
        ) from exc
    return sync_playwright


def capture_dom_inventory(page: Any, label: str, logs_dir: Path) -> Path:
    """Save sanitized interactive element attributes for selector verification.

    Never captures password values or session tokens.

    Never raises, either. This is called *while building an error message* -
    "iERP rejected the login, inspect this dump" - and reading the DOM runs
    JavaScript in the page. If iERP is mid-navigation at that moment, which
    after a rejected Sign In it often is, that read fails. Letting it throw
    replaced a clear explanation with "Execution context was destroyed", so
    the one thing meant to explain the failure was hiding it.
    """
    try:
        return _capture_dom_inventory(page, label, logs_dir)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not capture a DOM dump for %s: %s", label, exc)
        return Path(f"(no DOM dump: the page was navigating - {type(exc).__name__})")


def _capture_dom_inventory(page: Any, label: str, logs_dir: Path) -> Path:
    logs_dir.mkdir(parents=True, exist_ok=True)
    safe_label = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in label)
    out_path = logs_dir / f"dom_inventory_{safe_label}.json"

    elements = page.evaluate(
        """() => {
            const items = [];
            const nodes = document.querySelectorAll('input, select, textarea, button, a, table');
            for (const el of nodes) {
                const tag = el.tagName.toLowerCase();
                const type = (el.getAttribute('type') || '').toLowerCase();
                const id = el.id || '';
                const name = el.getAttribute('name') || '';
                const cls = el.className && typeof el.className === 'string' ? el.className : '';
                const placeholder = el.getAttribute('placeholder') || '';
                const href = el.getAttribute('href') || '';
                const onclick = el.getAttribute('onclick') || '';
                const text = (el.innerText || el.value || '').trim().slice(0, 120);
                items.push({
                    tag,
                    type,
                    id,
                    name,
                    class: cls.slice(0, 120),
                    placeholder,
                    href: href.slice(0, 200),
                    onclick: onclick.slice(0, 200),
                    text: type === 'password' ? '***REDACTED***' : text,
                });
            }
            return {
                url: window.location.href,
                title: document.title,
                element_count: items.length,
                elements: items,
            };
        }"""
    )

    out_path.write_text(json.dumps(elements, indent=2, ensure_ascii=False), encoding="utf-8")
    logger.info("Saved DOM inventory (%s elements) to %s", elements.get("element_count"), out_path)
    return out_path


def find_first_visible_locator(page: Any, candidates: list[str], timeout_ms: int = 3000) -> Any | None:
    """Return the first locator from candidates that is visible on the page."""
    for selector in candidates:
        locator = page.locator(selector).first
        try:
            if locator.count() > 0 and locator.is_visible(timeout=timeout_ms):
                return locator
        except Exception:
            continue
    return None


def read_stable_content(page: Any, attempts: int = 4, settle_ms: int = 1200) -> str:
    """Read page HTML, waiting out any ASP.NET postback still in flight.

    An iERP GridView pager fires a __doPostBack that can still be redirecting when
    `networkidle` first reports quiet, and calling `page.content()` in that window
    raises "Unable to retrieve content because the page is navigating". Retrying
    after the navigation settles is the documented way to handle this.
    """
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            page.wait_for_load_state("domcontentloaded")
            page.wait_for_load_state("networkidle")
            return page.content()
        except Exception as exc:  # noqa: BLE001 - Playwright raises a generic Error here
            last_error = exc
            if "navigating" not in str(exc).lower() and "changing the content" not in str(exc).lower():
                raise
            logger.debug(
                "Page still navigating on attempt %d/%d; waiting %dms.",
                attempt,
                attempts,
                settle_ms,
            )
            page.wait_for_timeout(settle_ms)

    raise ERPNavigationError(
        f"Page kept navigating after {attempts} attempts; could not read its HTML. "
        f"Last error: {last_error}"
    )


def click_postback(locator: Any, label: str = "control", timeout_ms: int = 15000) -> None:
    """Click a control that triggers an ASP.NET postback, without blocking on it.

    Playwright's `click()` does not return when the click lands: it then waits
    for any navigation the click scheduled, using the page's default timeout.
    iERP answers nearly every click with a postback, so on a slow link - a cloud
    server reaching iERP across the internet, rather than a laptop on the office
    network - that wait can expire *inside* `click()`. The caller's own retry and
    error handling never runs, and the run dies with a bare

        TimeoutError: Locator.click: Timeout 45000ms exceeded ...
        click action done - waiting for scheduled navigations to finish

    where the click in fact succeeded. `no_wait_after` hands the waiting back to
    the caller, which knows what it is waiting for (a URL change, a changed grid)
    and can retry or report properly.
    """
    try:
        locator.click(no_wait_after=True, timeout=timeout_ms)
    except Exception as exc:  # noqa: BLE001
        # The click may still have landed; let the caller's own wait decide.
        logger.warning("Click on %s reported %s; continuing to the explicit wait.", label, type(exc).__name__)


def click_and_navigate(page: Any, locator: Any, label: str = "control", timeout_ms: int = 45000) -> None:
    """Click a control that reloads the page, then wait for that reload.

    The companion to `click_postback`: use this where the click is expected to
    replace the page (a menu link, the Filter button). Clicking with
    `no_wait_after` and waiting here means a slow reply is waited out properly
    instead of expiring inside `click()`, while `expect_navigation` makes sure
    the code after the click sees the NEW page - without it the next line can
    read the old one and decide the click failed.
    """
    try:
        with page.expect_navigation(timeout=timeout_ms):
            locator.click(no_wait_after=True, timeout=min(timeout_ms, 20000))
    except Exception as exc:  # noqa: BLE001 - iERP may answer without a full navigation
        logger.warning("No page load seen after clicking %s (%s); continuing to check.", label, type(exc).__name__)
    try:
        page.wait_for_load_state("networkidle", timeout=timeout_ms)
    except Exception:  # noqa: BLE001 - a page that never goes quiet is not a failure
        pass


def wait_visible(page: Any, selector: str, timeout_ms: int) -> bool:
    """Is this selector actually on screen within the budget?

    iERP's sidebar keeps submenu links in the DOM while the menu is collapsed,
    so "the link exists" says nothing about whether it can be clicked. Waiting
    for it to become visible is what tells us the menu really opened - a fixed
    pause does not, and is either too short on a loaded server or wasted time
    on a fast one.
    """
    try:
        page.locator(selector).first.wait_for(state="visible", timeout=timeout_ms)
        return True
    except Exception:  # noqa: BLE001
        return False


def wait_for_url_contains(page: Any, fragment: str, timeout_ms: int) -> bool:
    """Poll until the page's URL contains `fragment`. iERP often moves in two
    steps (a reply, then a redirect by script), so one glance can land between."""
    deadline = time.monotonic() + max(timeout_ms, 1000) / 1000
    needle = fragment.lower()
    while True:
        try:
            if needle in page.url.lower():
                return True
        except Exception:  # noqa: BLE001 - mid-navigation; look again
            pass
        if time.monotonic() >= deadline:
            return False
        try:
            page.wait_for_timeout(250)
        except Exception:  # noqa: BLE001
            return False


def describe_page(page: Any) -> str:
    """Where the browser actually is, for error messages. Production failures are
    read from the run log, where the URL and title say far more than a stack."""
    try:
        return f"{page.url} ({page.title()!r})"
    except Exception:  # noqa: BLE001
        return "an unreadable page"


# Chromium starts a lot of machinery a scripted ERP session never uses. On a
# small instance that machinery is the difference between running and being
# killed for using too much memory, so it is all switched off.
LAUNCH_ARGS = [
    # Containers give Chromium a tiny /dev/shm; without this it crashes on
    # bigger pages.
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-software-rasterizer",
    # One renderer for the whole session instead of one per tab.
    "--renderer-process-limit=1",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-sync",
    "--disable-translate",
    "--disable-background-timer-throttling",
    "--mute-audio",
    "--no-first-run",
    "--no-default-browser-check",
]

# Resource types this agent never looks at.
#
# Images are NOT in this list, and must not be: iERP's "attach document" control
# is an <img>, and an image whose request was aborted collapses to zero size, so
# Playwright stops seeing it as visible and no supporting document can be
# downloaded. A live run against iERP on 09-Dec-2026 failed exactly that way.
# Fonts and video cannot be clicked, so dropping those is safe.
BLOCKED_RESOURCE_TYPES = {"font", "media"}


def _block_heavy_resources(context: Any) -> None:
    """Abort requests for fonts and video across the whole context.

    Downloads are unaffected: a download is a "document" navigation that
    Chromium hands to the download manager, not one of the types above.
    """

    def handler(route: Any) -> None:
        try:
            if route.request.resource_type in BLOCKED_RESOURCE_TYPES:
                route.abort()
            else:
                route.continue_()
        except Exception:  # noqa: BLE001 - a route that vanished mid-flight is harmless
            pass

    try:
        context.route("**/*", handler)
    except Exception as exc:  # noqa: BLE001 - never fail a run over an optimisation
        logger.warning("Could not install the resource filter (%s); loading every resource.", exc)


@contextmanager
def erp_browser_session(cfg: AppConfig) -> Iterator[tuple[Any, Any]]:
    """Open an authenticated-ready Playwright Chromium browser context and page."""
    sync_playwright = _import_playwright()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=cfg.erp.headless,
            slow_mo=cfg.erp.slow_mo_ms,
            args=list(LAUNCH_ARGS),
        )
        # A smaller window means a smaller framebuffer. iERP's layout is a table,
        # not a responsive design, so this changes nothing it has to find.
        context = browser.new_context(accept_downloads=True, viewport={"width": 1280, "height": 800})
        context.set_default_timeout(cfg.erp.navigation_timeout_ms)
        if cfg.erp.block_heavy_resources:
            _block_heavy_resources(context)
        page = context.new_page()
        try:
            yield context, page
        finally:
            context.close()
            browser.close()


# --------------------------------------------------------------------------
# Transient network failures
# --------------------------------------------------------------------------
# A voucher that could not be opened is reported as SUSPECT, which is right
# when iERP says something unexpected - and wrong when the network simply
# blinked. "ERR_NAME_NOT_RESOLVED" means DNS did not answer for a moment; the
# voucher is fine and nobody needs to look at it by hand. These are retried
# instead.

_TRANSIENT_MARKERS = (
    "err_name_not_resolved",
    "err_internet_disconnected",
    "err_connection_reset",
    "err_connection_closed",
    "err_connection_refused",
    "err_connection_timed_out",
    "err_network_changed",
    "err_address_unreachable",
    "err_proxy_connection_failed",
    "err_empty_response",
    "err_socket_not_connected",
    "err_timed_out",
    "err_tunnel_connection_failed",
    "ns_error_net",
)

# Deliberately not retried: the browser being gone means the run was stopped or
# has already failed, and trying again would only wait on a browser that is
# never coming back.
_FATAL_MARKERS = (
    "target page, context or browser has been closed",
    "browser has been closed",
    "connection closed while reading from the driver",
    "execution context was destroyed",
)

TRANSIENT_RETRY_WAITS = (3.0, 8.0, 20.0)


def is_transient_network_error(exc: BaseException) -> bool:
    """True when the failure is the network, not the voucher."""
    text = f"{type(exc).__name__}: {exc}".lower()
    if any(marker in text for marker in _FATAL_MARKERS):
        return False
    return any(marker in text for marker in _TRANSIENT_MARKERS)


def retry_on_network_error(what: str, call: Any, on_retry: Any = None) -> Any:
    """Run `call`, trying again when the network - not iERP - is at fault.

    Anything else is raised at once: a voucher iERP genuinely cannot show is a
    real finding, and retrying it three times would only make the run slower.
    """
    last: BaseException | None = None
    for attempt, wait in enumerate((*TRANSIENT_RETRY_WAITS, None), start=1):
        try:
            return call()
        except Exception as exc:  # noqa: BLE001
            if wait is None or not is_transient_network_error(exc):
                raise
            last = exc
            message = (f"{what}: network problem on attempt {attempt} "
                       f"({type(exc).__name__}); trying again in {wait:.0f}s.")
            logger.warning("%s %s", message, exc)
            if on_retry is not None:
                on_retry(message)
            time.sleep(wait)
    raise last  # unreachable; the loop either returns or raises
