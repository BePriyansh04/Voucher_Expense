"""Supporting documents that arrive inside a zip.

People attach a zip when a claim has several bills, and the agent used to see
one unreadable file and report the whole voucher as missing its supporting
documents. The evidence was there; nothing had looked inside.

Each usable member is unpacked to its own file so it travels through the rest
of the run as an ordinary attachment: read by Gemini, matched against what the
expense head requires, and listed in the report under its own name.
"""

from __future__ import annotations

import logging
import zipfile
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

ARCHIVE_EXTENSIONS = {".zip"}

# A zip from a phone can hold a lot that is not evidence.
_IGNORED_PARTS = {"__MACOSX"}
_IGNORED_NAMES = {".ds_store", "thumbs.db", "desktop.ini"}

# One voucher's worth of bills, not a disk image. These stop a damaged or
# hostile zip from filling the host - a 512 MB instance has no room to spare.
MAX_MEMBERS = 40
MAX_MEMBER_BYTES = 25 * 1024 * 1024
MAX_TOTAL_BYTES = 100 * 1024 * 1024


@dataclass
class ExtractedMember:
    path: Path
    name: str          # the name inside the zip, for the report
    size_bytes: int


def is_archive(filename: str) -> bool:
    return Path(filename).suffix.lower() in ARCHIVE_EXTENSIONS


def _is_wanted(info: zipfile.ZipInfo, keep_suffixes: set[str]) -> bool:
    if info.is_dir():
        return False
    parts = Path(info.filename).parts
    if any(p in _IGNORED_PARTS for p in parts):
        return False
    name = Path(info.filename).name
    if not name or name.startswith("."):
        return False
    if name.lower() in _IGNORED_NAMES:
        return False
    return Path(name).suffix.lower() in keep_suffixes


def _safe_name(raw: str) -> str:
    """A flat filename that cannot escape the folder it is written into.

    A zip can name a member "../../x" or "C:/Windows/x" and a naive extract
    writes exactly there. Only the final component is kept.
    """
    name = Path(raw.replace("\\", "/")).name
    cleaned = "".join(ch for ch in name if ch.isalnum() or ch in "-_. ()[]&+")
    return cleaned.strip() or "file"


def extract_documents(archive_path: Path, dest_dir: Path, keep_suffixes: set[str],
                      prefix: str = "") -> list[ExtractedMember]:
    """Unpack the readable documents from a zip. Never raises.

    A zip that cannot be opened, or holds nothing readable, returns an empty
    list - the caller then treats it exactly as it did before, so a broken
    archive is no worse than it was.
    """
    if not zipfile.is_zipfile(archive_path):
        logger.warning("%s has a .zip name but is not a zip file.", archive_path.name)
        return []

    out: list[ExtractedMember] = []
    total = 0
    try:
        with zipfile.ZipFile(archive_path) as archive:
            wanted = [i for i in archive.infolist() if _is_wanted(i, keep_suffixes)]
            if len(wanted) > MAX_MEMBERS:
                logger.warning("%s holds %d documents; reading the first %d.",
                               archive_path.name, len(wanted), MAX_MEMBERS)
                wanted = wanted[:MAX_MEMBERS]

            dest_dir.mkdir(parents=True, exist_ok=True)
            for index, info in enumerate(wanted, start=1):
                if info.file_size > MAX_MEMBER_BYTES:
                    logger.warning("Skipping %s in %s: %d bytes is too large to be a bill.",
                                   info.filename, archive_path.name, info.file_size)
                    continue
                if total + info.file_size > MAX_TOTAL_BYTES:
                    logger.warning("Stopping at %d document(s) from %s: the rest would not fit.",
                                   len(out), archive_path.name)
                    break
                try:
                    data = archive.read(info)
                except Exception as exc:  # noqa: BLE001 - one bad member, not the whole zip
                    logger.warning("Could not read %s from %s: %s", info.filename, archive_path.name, exc)
                    continue
                if not data:
                    continue
                target = dest_dir / f"{prefix}{index:02d}_{_safe_name(info.filename)}"
                target.write_bytes(data)
                total += len(data)
                out.append(ExtractedMember(path=target, name=info.filename, size_bytes=len(data)))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not open %s: %s", archive_path.name, exc)
        return out

    logger.info("Read %d supporting document(s) out of %s.", len(out), archive_path.name)
    return out
