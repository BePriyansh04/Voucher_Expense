"""How close this container is to the memory limit it will be killed for crossing.

A hosted container is killed without warning when it goes over its memory
limit. For this agent that meant a long run dying at some arbitrary voucher,
with nothing to show for the vouchers it had already done: on a host with no
disk, the database goes with the process.

Being killed is avoidable. The kernel publishes both the current usage and the
limit, so the run can watch its own headroom and stop *itself* while it still
can - finishing the checks it has queued, writing the report, and saying where
it got to. A short report plus "stopped at voucher 34 of 93" is worth far more
than a crash at voucher 34.

The numbers come from the cgroup the process is in, which is what the host
actually enforces, and which counts Chromium's memory too because the browser
runs inside the same container. Outside a container - a laptop - there is no
limit to read and the guard turns itself off.
"""

from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

# cgroup v2 (what modern hosts, Render included, use), then v1 as a fallback.
_V2_USAGE = Path("/sys/fs/cgroup/memory.current")
_V2_LIMIT = Path("/sys/fs/cgroup/memory.max")
_V1_USAGE = Path("/sys/fs/cgroup/memory/memory.usage_in_bytes")
_V1_LIMIT = Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")

# cgroup v1 reports "no limit" as a huge sentinel rather than a word.
_V1_UNLIMITED = 1 << 62


def _read_int(path: Path) -> int | None:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return None
    if text == "max":  # cgroup v2's way of saying "no limit"
        return None
    try:
        return int(text)
    except ValueError:
        return None


def read_usage() -> tuple[int, int] | None:
    """(bytes_used, bytes_allowed) for this container, or None if there is no limit.

    None is the normal answer on a developer's machine, and it means the guard
    does nothing - which is right, because nothing is going to kill the run
    there.
    """
    for usage_path, limit_path in ((_V2_USAGE, _V2_LIMIT), (_V1_USAGE, _V1_LIMIT)):
        used, limit = _read_int(usage_path), _read_int(limit_path)
        if used is None or limit is None or limit <= 0 or limit >= _V1_UNLIMITED:
            continue
        return used, limit
    return None


def usage_fraction() -> float | None:
    """How much of the container's memory is in use, 0.0-1.0, or None if unlimited."""
    reading = read_usage()
    if reading is None:
        return None
    used, limit = reading
    return used / limit


def describe() -> str:
    """"312 MB of 512 MB (61%)", or a note that there is no limit."""
    reading = read_usage()
    if reading is None:
        return "no container memory limit"
    used, limit = reading
    return f"{used / 1048576:.0f} MB of {limit / 1048576:.0f} MB ({used / limit:.0%})"


class MemoryGuard:
    """Decides when a run should stop itself rather than be killed.

    `stop_at` is the fraction of the limit at which to stop, e.g. 0.85. It needs
    to leave real headroom: the check happens between vouchers, and one more
    voucher costs 10-12 MB of browser plus whatever its documents need, so
    stopping at 99% would simply be killed on the next one.
    """

    def __init__(self, stop_at: float) -> None:
        self.stop_at = stop_at
        self.enabled = stop_at > 0 and read_usage() is not None
        self.stopped_at_fraction: float | None = None

    def should_stop(self) -> bool:
        if not self.enabled:
            return False
        fraction = usage_fraction()
        if fraction is None or fraction < self.stop_at:
            return False
        self.stopped_at_fraction = fraction
        logger.warning(
            "Memory guard tripped at %.0f%% of the container limit (%s); stopping this run cleanly.",
            fraction * 100,
            describe(),
        )
        return True

    def reason(self) -> str:
        pct = f"{self.stopped_at_fraction:.0%}" if self.stopped_at_fraction else "its limit"
        return (
            f"Stopped early: this server was using {pct} of the memory it is allowed "
            f"({describe()}), and the host kills the service without warning when it goes over. "
            "The vouchers checked so far are in the report below."
        )
