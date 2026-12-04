"""Playwright browser session manager and safe DOM utilities for Desire iERP."""

from __future__ import annotations

import json
import logging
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
    """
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


@contextmanager
def erp_browser_session(cfg: AppConfig) -> Iterator[tuple[Any, Any]]:
    """Open an authenticated-ready Playwright Chromium browser context and page."""
    sync_playwright = _import_playwright()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=cfg.erp.headless,
            slow_mo=cfg.erp.slow_mo_ms,
            # Containers give Chromium a tiny /dev/shm; without this flag it
            # crashes on bigger pages. GPU off saves memory on small hosts.
            args=["--disable-dev-shm-usage", "--disable-gpu"],
        )
        context = browser.new_context(accept_downloads=True)
        context.set_default_timeout(cfg.erp.navigation_timeout_ms)
        page = context.new_page()
        try:
            yield context, page
        finally:
            context.close()
            browser.close()
