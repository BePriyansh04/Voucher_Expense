"""Killing a run's browser outright, instead of asking it to stop.

A cooperative stop - a flag the voucher loop reads between vouchers - can take
minutes to take effect, because a single iERP page load is allowed two of them.
Someone who presses Stop wants the run to end now, not at the next convenient
moment.

So Stop kills the browser. Playwright runs Chromium and its own Node driver as
child processes of this one; killing them makes whatever Playwright call is in
flight fail immediately, and the run unwinds through its own error handling.

Only this process's own descendants are touched, and only ones that look like a
browser or the Playwright driver. Nothing else this server started is at risk,
and nothing outside it can be reached at all.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# Chromium under Playwright, by the names it runs under on Windows and Linux.
BROWSER_NAMES = {
    "chrome", "chrome.exe",
    "chromium", "chromium.exe", "chromium-browser",
    "headless_shell", "headless_shell.exe",
    "msedge", "msedge.exe",
    "node", "node.exe",          # the Playwright driver that owns the browser
}


def _psutil():
    try:
        import psutil
    except ImportError:  # pragma: no cover - psutil ships in requirements.txt
        logger.warning("psutil is not installed, so a run cannot be killed outright.")
        return None
    return psutil


def browser_processes() -> list:
    """This process's browser and driver descendants, innermost first.

    Innermost first matters: killing the driver first can leave Chromium behind
    as an orphan, still holding the memory the kill was meant to free.
    """
    psutil = _psutil()
    if psutil is None:
        return []
    try:
        children = psutil.Process().children(recursive=True)
    except Exception as exc:  # noqa: BLE001 - never let a diagnostic kill the caller
        logger.warning("Could not list child processes: %s", exc)
        return []

    found = []
    for proc in children:
        try:
            if proc.name().lower() in BROWSER_NAMES:
                found.append(proc)
        except Exception:  # noqa: BLE001 - it exited while we looked at it
            continue
    found.sort(key=lambda p: p.pid, reverse=True)
    return found


def kill_browser(timeout: float = 3.0) -> int:
    """Kill the run's browser now. Returns how many processes were ended.

    Asks politely first and follows up with a hard kill, because a Chromium
    told to terminate while it is loading a page does not always go.
    """
    psutil = _psutil()
    targets = browser_processes()
    if not targets:
        return 0

    for proc in targets:
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001 - already gone
            continue

    gone, alive = psutil.wait_procs(targets, timeout=timeout)
    for proc in alive:
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            continue
    if alive:
        psutil.wait_procs(alive, timeout=timeout)

    logger.info("Killed %d browser process(es) to stop a run.", len(targets))
    return len(targets)
